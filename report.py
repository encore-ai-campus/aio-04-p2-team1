"""HTML rendering for current and historical verification records."""
import json
from datetime import UTC, datetime
from html import escape

from common import execution_environment


def display_value(value):
    if value is None:
        return "미수집"
    if isinstance(value, bool):
        return "예" if value else "아니오"
    return str(value)



def report_html(results):
    status_labels = {
        "passed": ("통과", "pass"), "failed": ("실패", "fail"),
        "skipped": ("건너뜀", "skip"), "unverified": ("미확인", "unknown"),
    }
    provider_labels = {"codex": "Codex", "claude": "Claude", "gemini": "Gemini API",
                       "antigravity": "Antigravity", "chatgpt": "ChatGPT"}
    surface_labels = {"APP_SERVER": "App Server", "APP": "데스크톱 앱", "WEB": "웹",
                      "CLI": "CLI", "API": "직접 API"}
    token_labels = {
        "input": "입력", "uncached_input": "미캐시 입력", "output": "출력",
        "cached_input": "캐시 입력", "cache_write": "캐시 쓰기", "thinking": "추론", "total": "합계",
    }
    summary = [("검증 대상", len(results))]
    for status, (label, _) in status_labels.items():
        summary.append((label, sum(item["status"] == status for item in results)))
    cards = "".join(f"<div class='metric'><span>{label}</span><strong>{count}</strong></div>"
                    for label, count in summary)

    sections = []
    for item in results:
        status, tone = status_labels.get(item["status"], ("미확인", "unknown"))
        label = escape(provider_labels.get(item["provider"], item["provider"]))
        environment = item.get("execution_environment") or execution_environment(item)
        surface = environment.get("surface")
        rows = [
            ("요청 모델", item.get("requested_model")),
            ("관측 모델", item.get("model")),
            ("실행 경로", surface_labels.get(surface, surface)),
            ("클라이언트", environment.get("client")),
            ("실행 모드", environment.get("mode")),
            ("수집 머신", environment.get("collector_machine")),
            ("수집 OS", environment.get("collector_os")),
            ("작업 상태", item.get("state")),
            ("OK 응답", item.get("reply_ok")),
            ("수집 출처", item.get("source")),
            ("수집 시각 (UTC)", item.get("timestamp")),
        ]
        checks = item.get("checks")
        if checks:
            rows.append(("판정 세부", " · ".join(
                f"{label}={'✓' if ok else '✗'}"
                for (key, label), ok in zip(
                    (("state_completed", "생성완료"), ("reply_ok", "OK응답"),
                     ("model_observed", "모델확인"), ("tokens_collected", "토큰수집"),
                     ("quota_collected", "한도수집")),
                    (checks.get("state_completed"), checks.get("reply_ok"),
                     checks.get("model_observed"), checks.get("tokens_collected"),
                     checks.get("quota_collected"))))))
        for field, title in (("http_status", "HTTP 상태"), ("request_trace_id", "요청 추적 ID"),
                             ("request_trace_source", "요청 추적 출처"), ("error_message", "공급자 오류 메시지")):
            if item["provider"] == "gemini" and field in item:
                rows.append((title, item[field]))
        for key, title in token_labels.items():
            tokens = item.get("tokens") or {}
            if key in tokens:
                rows.append((f"{title} 토큰", tokens[key]))
        if not item.get("tokens"):
            rows.append(("토큰 사용량", None))
        if item.get("schema_version"):
            rows.extend([
                ("결과 형식 버전", item["schema_version"]),
                ("모델 표시명", item["model_info"].get("display_name")),
                ("사용량 집계 범위", item["usage_info"].get("scope")),
            ])
            titles = {"model": "모델", "client": "클라이언트", "state": "상태",
                      "tokens": "토큰", "remaining_quota": "잔여 한도"}
            for field, title in titles.items():
                observation = item["collection_results"][field]
                rows.append((f"{title} 수집 판정", observation["status"]))
                if observation.get("reason"):
                    rows.append((f"{title} 수집 사유", observation["reason"]))
        table_rows = "".join(
            f"<tr><th scope='row'>{escape(key)}</th><td>{escape(display_value(value))}</td></tr>"
            for key, value in rows
        )
        quotas = []
        for field, title in (("quota_before", "실행 전"), ("quota_after", "실행 후")):
            for group, windows in (item.get(field) or {}).items():
                for slot, window in windows.items():
                    minutes = window.get("window_minutes")
                    window_label = {300: "5시간", 10080: "7일"}.get(minutes, f"{minutes}분" if minutes else slot)
                    reset = window.get("reset_unix")
                    reset_time = (datetime.fromtimestamp(reset, UTC).strftime("%Y-%m-%d %H:%M:%S")
                                  if reset is not None else "미수집")
                    quotas.append((title, group, window_label, window.get("used_percent"),
                                   window.get("remaining_percent"), reset_time))
        if quotas:
            quota_rows = "".join("<tr>" + "".join(f"<td>{escape(display_value(value))}</td>"
                                  for value in row) + "</tr>" for row in quotas)
            quota_panel = f"""<h3>관측 한도</h3><div class="table-wrap"><table class="quota-table">
                <thead><tr><th>시점</th><th>버킷</th><th>기간</th><th>사용률 (%)</th>
                <th>잔여율 (%)</th><th>리셋 (UTC)</th></tr></thead><tbody>{quota_rows}</tbody></table></div>"""
        elif item.get("quota"):
            quota_panel = "<h3>한도 이벤트</h3><pre>" + escape(
                json.dumps(item["quota"], ensure_ascii=False, indent=2)) + "</pre>"
        else:
            quota_panel = "<p class='muted'>한도 데이터 미수집</p>"
        note = "".join(f"<p class='note'>{escape(item[key])}</p>"
                       for key in ("detail", "quota_note") if item.get(key))
        detail = escape(json.dumps(item, indent=2, ensure_ascii=False))
        sections.append(f"""<section class="panel">
            <div class="panel-head"><h2>{label}</h2><span class="badge {tone}">{status}</span></div>
            {note}<table class="fields"><tbody>{table_rows}</tbody></table>{quota_panel}
            <details><summary>상세 결과 JSON</summary><pre>{detail}</pre></details></section>""")

    run_id = escape(results[0]["run_id"])
    first_timestamp = escape(results[0]["timestamp"])
    panels = "".join(sections)
    return f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AgentCenter · 모델 검증 결과</title>
<style>
:root {{color-scheme: dark; --bg:#071019; --panel:#101e2c; --line:#274857; --text:#e7f4fb;
         --muted:#a1b8c5; --cyan:#56e2ec; --green:#70ebbd; --yellow:#ffd181; --red:#ffa9b0;}}
* {{box-sizing:border-box}}
body {{margin:0;color:var(--text);font:15px/1.5 "Malgun Gothic", "Segoe UI", sans-serif;
      background: radial-gradient(ellipse at 80% 0%, #133444 0, transparent 34%), var(--bg)}}
main {{width:min(1320px, 100% - 48px);margin:0 auto;padding:32px 0 48px}}
header {{display:flex;justify-content:space-between;align-items:flex-end;gap:20px;
         border-bottom:1px solid var(--line);padding-bottom:18px;margin-bottom:22px}}
h1,h2,h3,p {{margin:0}} h1 {{font-size:clamp(24px,4vw,38px);line-height:1.15}}
h2 {{font-size:20px}} h3 {{margin-top:14px;font-size:15px}} header strong {{color:var(--cyan)}}
.meta {{color:var(--muted);text-align:right;font-size:13px;overflow-wrap:anywhere}}
.actions {{margin-top:6px}} a {{color:var(--cyan)}} a:focus-visible,summary:focus-visible {{outline:2px solid var(--cyan)}}
.overview {{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:18px}}
.metric,.panel {{background:linear-gradient(150deg,#142635,var(--panel));border:1px solid var(--line);border-radius:12px}}
.metric {{padding:13px 16px;border-top-color:#3c9ca8}} .metric span {{color:var(--muted)}}
.metric strong {{display:block;color:var(--cyan);font-size:29px;font-variant-numeric:tabular-nums}}
.results {{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(355px,100%),1fr));gap:16px;align-items:start}}
.panel {{padding:17px;min-width:0}}
.panel-head {{display:flex;align-items:center;justify-content:space-between;gap:10px;
              padding-bottom:10px;border-bottom:1px solid var(--line)}}
.badge {{border:1px solid currentColor;border-radius:999px;padding:3px 10px;font-size:12px;white-space:nowrap}}
.pass {{color:var(--green)}} .fail {{color:var(--red)}} .skip {{color:var(--yellow)}} .unknown {{color:#b7b5ff}}
.note,.muted {{color:var(--muted);font-size:13px;margin-top:10px;overflow-wrap:anywhere}}
.note {{border-left:2px solid #49818f;padding-left:9px}}
table {{width:100%;border-collapse:collapse;font-size:13px}}
th,td {{padding:7px 5px;border-bottom:1px solid #263c4b;text-align:left;vertical-align:top;overflow-wrap:anywhere}}
.fields th {{width:42%;color:var(--muted);font-weight:500}}
.quota-table th {{color:var(--cyan);font-weight:600}} .table-wrap {{overflow-x:auto}}
details {{margin-top:15px;border-top:1px solid var(--line);padding-top:9px}}
summary {{color:var(--cyan);cursor:pointer;font-size:13px}} pre {{margin:10px 0 0;background:#08131d;padding:10px;
       border-radius:8px;font:12px/1.5 Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere}}
@media(max-width:650px) {{main {{width:calc(100% - 24px);padding-top:18px}} header {{display:block}}
 .meta {{margin-top:10px;text-align:left}} .overview {{grid-template-columns:repeat(2,1fr)}}}}
</style>
</head>
<body><main>
<header><div><strong>AgentCenter</strong><h1>모델 검증 결과</h1></div>
<div class="meta"><div>실행 ID <code>{run_id}</code></div><div>{first_timestamp}</div>
<div class="actions"><a href="{run_id}.txt">텍스트 로그 열기</a></div></div></header>
<section class="overview" aria-label="검증 요약">{cards}</section>
<div class="results">{panels}</div>
</main></body></html>
"""

