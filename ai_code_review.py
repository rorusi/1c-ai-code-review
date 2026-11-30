import os
import sys
import subprocess
import json
import smtplib
import markdown
import tempfile, shutil
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from git import Repo
import ollama

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).resolve().parent
TARGET_EXT = (".bsl", ".os")

DEFAULT = {
    "repo_path": "",
    "bsl_ls_path": "",
    "ollama_host": "http://localhost:11434",
    "model": "qwen3:14b",
    "num_ctx": 8192,
    "temperature": 0.0,
    "model_timeout_sec": 30,
    "max_issues_per_file": 15,
    "work_dir": "_bsl_tmp",
    "smtp_server": "smtp.yandex.ru",
    "smtp_port": 465,
    "smtp_user": "",
    "authors": {},                   
}

def load_config(path: Path) -> dict:
    cfg = dict(DEFAULT)
    cfg.update(json.loads(path.read_text(encoding="utf-8")))
    for key in ("repo_path", "bsl_ls_path"):
        if not cfg[key]:
            sys.exit(f"В {path} не задано поле {key}")
    p = Path(cfg["work_dir"])
    cfg["work_dir"] = p if p.is_absolute() else HERE / p
    return cfg

def run_bsl_analysis(cfg, file_path: str) -> list:
    cfg["work_dir"].mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cfg["work_dir"]) as tmp:
        tmp = Path(tmp)
        src_dir = tmp / "src"
        out_dir = tmp / "out"
        src_dir.mkdir()
        out_dir.mkdir()
        shutil.copy(file_path, src_dir / Path(file_path).name)

        cmd = [cfg["bsl_ls_path"], "--analyze",
               "--srcDir", str(src_dir),
               "--reporter", "json",
               "--outputDir", str(out_dir)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               encoding="utf-8", errors="ignore", cwd=str(tmp))
        except Exception as e:
            print(f"Не удалось запустить BSL LS: {e}")
            return None

        report = out_dir / "bsl-json.json"
        if not report.exists():
            print("Отчёт не создан. returncode =", r.returncode)
            print(r.stderr[-1500:])
            return None

        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"Не удалось прочитать отчёт BSL LS: {e}")
            return None

    issues = []
    for info in data.get("fileinfos", []):
        for d in info.get("diagnostics", []):
            issues.append({
                "line": d["range"]["start"]["line"] + 1,
                "code": d.get("code", ""),
                "message": d.get("message", ""),
            })
    return issues

EXPLAIN_PROMPT = (
    "Ты 1С-разработчик. Тебе дан фрагмент кода с номерами строк и одно замечание анализатора.\n"
    "Объясни в 1–2 предложениях, в чём проблема, и предложи минимальное исправление.\n"
    "Правила: не придумывай несуществующие методы и параметры; не повторяй замечание дословно; "
    "если причина в опечатке в имени, скажи об этом; пиши по-русски."
)

class ModelError(Exception):
    pass

def explain_issue(client, cfg, code: str, issue: dict) -> str:
    lines = code.splitlines()
    n = issue["line"]
    a, b = max(1, n - 3), min(len(lines), n + 3)
    snippet = "\n".join(f"{i}: {lines[i-1]}" for i in range(a, b + 1))
    user = f"Код:\n{snippet}\n\nЗамечание: строка {n}, [{issue['code']}] {issue['message']}"
    try:
        r = client.chat(model=cfg["model"],
                        messages=[{"role": "system", "content": EXPLAIN_PROMPT},
                                  {"role": "user", "content": user}],
                        think=False,
                        options={"temperature": cfg["temperature"], "num_ctx": cfg["num_ctx"]})
    except Exception as e:
        raise ModelError(f"Ошибка вызова модели: {e}") from e

    text = (r["message"]["content"] or "").strip()
    if not text:
        raise ModelError("Пустой ответ модели")
    if getattr(r, "done_reason", None) == "length":
        raise ModelError("Ответ модели оборван по лимиту токенов")
    return text

def build_report(client, cfg, file_rel_path: str, code: str, issues: list) -> str:
    if not issues:
        return f"### {file_rel_path}\nЗамечаний нет.\n"
    out = [f"### {file_rel_path}\n", "| Строка | Правило | Сообщение |", "|---|---|---|"]
    for i in sorted(issues, key=lambda x: x["line"]):
        msg = i['message'].replace("|", "\\|")
        out.append(f"| {i['line']} | {i['code']} | {msg} |")
    out.append("\n**Пояснения ИИ:**\n")
    for i in sorted(issues, key=lambda x: x["line"]):
        out.append(f"- **Строка {i['line']} [{i['code']}]:** {explain_issue(client, cfg, code, i)}")
    return "\n".join(out) + "\n"

def send_email_report(cfg, target_email: str, ai_report_md: str):
    password = os.environ.get("SMTP_PASSWORD")

    msg = MIMEMultipart('alternative')
    msg['Subject'] = "Автоматический Code Review коммита"
    msg['From'] = cfg["smtp_user"]
    msg['To'] = target_email

    html_content = markdown.markdown(
        ai_report_md, 
        extensions=['fenced_code', 'tables']
    )

    html_body = f"""
    <html>
        <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
            <h2 style="color: #d32f2f;">Результаты проверки коммита ИИ-Агентом</h2>
            <p>Привет! Сводный анализ изменений во всех модифицированных модулях текущего коммита:</p>
            <hr style="border: 0; border-top: 1px solid #ccc; margin: 20px 0;">
            <div style="background: #fdfefe; border-left: 4px solid #d32f2f; padding: 15px;">
                {html_content}
            </div>
            <hr style="border: 0; border-top: 1px solid #ccc; margin: 20px 0;">
            <p style="font-size: 12px; color: #777;">Это автоматическое сообщение. Проект выполнен в рамках учебной практики.</p>
        </body>
    </html>
    """
    msg.attach(MIMEText(html_body, 'html', 'utf-8'))
    try:
        with smtplib.SMTP_SSL(cfg["smtp_server"], cfg["smtp_port"]) as server:
            server.login(cfg["smtp_user"], password)
            server.sendmail(cfg["smtp_user"], target_email, msg.as_string())
        print(f"Сводный отчет успешно отправлен на почту: {target_email}")
    except Exception as e:
        print(f"Не удалось отправить email: {e}")

if __name__ == "__main__":
    cfg = load_config(HERE / "config.json")

    repo = Repo(cfg["repo_path"])
    last_commit = repo.head.commit

    author = last_commit.author.name
    fallback_email = last_commit.author.email

    if not last_commit.parents:
        from git import NULL_TREE
        diffs = last_commit.diff(NULL_TREE, create_patch=True)
    else:
        diffs = last_commit.parents[0].diff(last_commit, create_patch=True)

    report_parts = []

    for d in diffs:
        file_rel_path = d.b_path or d.a_path
        if not (file_rel_path and file_rel_path.lower().endswith((".bsl", ".os"))):
            continue

        full_file_path = os.path.join(cfg["repo_path"], file_rel_path)
        if not os.path.exists(full_file_path):   
            continue

        with open(full_file_path, "r", encoding="utf-8", errors="ignore") as f:
            code = f.read()

        print(f"   Анализ: {file_rel_path}")

        bsl_issues = run_bsl_analysis(cfg, full_file_path)
        analyzer_failed = bsl_issues is None
        issues = (bsl_issues or [])

        issues.sort(key=lambda x: (x["code"] != "ParseError", x["line"]))
        issues = issues[:cfg["max_issues_per_file"]]

        client = ollama.Client(host=cfg["ollama_host"], timeout=cfg["model_timeout_sec"])

        try:
            part = build_report(client, cfg, file_rel_path, code, issues)
        except ModelError as e:
            print(f"Проверка не завершена: {e}")
            sys.exit(1)

        if analyzer_failed:
            part = ("BSL Language Server не отработал, ниже только "
                    "результаты дополнительных проверок.\n\n") + part
        report_parts.append(part)

    if not report_parts:
        print("В коммите нет изменённых файлов 1С (.bsl/.os). Завершение.")
        sys.exit(0)

    ai_report = "\n\n".join(report_parts)

    recipient_email = cfg["authors"].get(author, fallback_email)
    if recipient_email:
        send_email_report(cfg, recipient_email, ai_report)
    else:
        print("Ошибка: не найден email получателя.")

    print("Конвейер завершил работу.")