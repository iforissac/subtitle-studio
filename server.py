"""Zero-dependency HTTP server for the mobile-friendly Subtitle Studio MVP.
Supports streaming large MP4 uploads, Range video playback on iOS Safari,
optional PIN access protection, live frame previews, and one-tap MP4/SRT downloads.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import socket
import threading
import time
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from pipeline import (
    HIGHLIGHT_COLORS,
    LLM_PROVIDERS,
    STYLE_PRESETS,
    build_aligned_cues,
    burn_video,
    detect_silences,
    export_ass,
    export_srt,
    extract_wav,
    polish_cues_with_llm,
    probe_media,
    render_preview_frame,
    run_whisper,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
JOBS_DIR = BASE_DIR / "jobs"
ENV_PATH = BASE_DIR / ".env"

JOBS_DIR.mkdir(parents=True, exist_ok=True)
STATE_LOCK = threading.Lock()


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("LLM_PROVIDER", "LLM_API_KEY", "LLM_MODEL", "GEMINI_API_KEY", "ACCESS_PIN", "NGROK_DOMAIN", "PORT"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def save_env_values(updates: dict[str, str]) -> None:
    cur = load_env()
    for k, v in updates.items():
        if v is None:
            continue
        cur[k] = v.strip()
    allowed = ("LLM_PROVIDER", "LLM_API_KEY", "LLM_MODEL", "GEMINI_API_KEY", "ACCESS_PIN", "NGROK_DOMAIN", "PORT")
    lines = [f"{k}={v}" for k, v in cur.items() if k in allowed and v]
    ENV_PATH.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def resolve_llm_config(env: dict[str, str]) -> tuple[str, str, str]:
    api_key = env.get("LLM_API_KEY", "").strip()
    provider = env.get("LLM_PROVIDER", "zhipu").strip() or "zhipu"
    model = env.get("LLM_MODEL", "").strip()
    if not api_key and env.get("GEMINI_API_KEY", "").strip():
        api_key = env["GEMINI_API_KEY"].strip()
        provider = "gemini"
    return provider, api_key, model


def job_dir(job_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise ValueError("Invalid job_id")
    return JOBS_DIR / job_id


def read_job(job_id: str) -> dict[str, Any]:
    p = job_dir(job_id) / "state.json"
    if not p.exists():
        raise FileNotFoundError("找不到這個工作項目")
    with STATE_LOCK:
        return json.loads(p.read_text(encoding="utf-8"))


def write_job(job_id: str, data: dict[str, Any]) -> None:
    p = job_dir(job_id) / "state.json"
    with STATE_LOCK:
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def update_job(job_id: str, **fields: Any) -> dict[str, Any]:
    with STATE_LOCK:
        p = job_dir(job_id) / "state.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        data.update(fields)
        data["updated_at"] = time.time()
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return data


def _run_transcribe_worker(job_id: str, opts: dict[str, Any]) -> None:
    jdir = job_dir(job_id)
    try:
        state = read_job(job_id)
        src = jdir / state["input_filename"]
        wav = jdir / "audio.wav"
        whisper_prefix = jdir / "whisper_out"

        update_job(job_id, status="extracting", progress_text="正在提取音訊與偵測氣口停頓…", error="")
        extract_wav(src, wav)
        silences = detect_silences(wav)

        lang = opts.get("language", "yue")
        target_script = opts.get("target_script", "trad")
        bilingual = bool(opts.get("bilingual", False))
        auto_highlight = bool(opts.get("auto_highlight", False))
        reference_script = str(opts.get("reference_script") or "")

        update_job(job_id, status="transcribing", progress_text="正在用本機 Whisper 逐字對齊時間軸…")
        whisper_json = run_whisper(wav, whisper_prefix, language=lang)
        cues = build_aligned_cues(whisper_json, silences, target_script=target_script)

        if not cues:
            raise RuntimeError("沒有偵測到語音內容，請確認影片內有聲音。")

        env = load_env()
        provider, api_key, model_override = resolve_llm_config(env)
        polish_note = "已使用本機 OpenCC 轉換繁體（在右上角 ⚙️ 填入免費 API Key 即可自動把粵語轉成自然書面語）"

        if api_key:
            prov_label = LLM_PROVIDERS.get(provider, {}).get("label", provider).split("（")[0]
            update_job(job_id, status="polishing", progress_text=f"正在用 {prov_label} 潤飾成自然書面中文…")
            try:
                cues, _ = polish_cues_with_llm(
                    cues,
                    api_key=api_key,
                    provider=provider,
                    model_override=model_override,
                    target_script=target_script,
                    bilingual=bilingual,
                    auto_highlight=auto_highlight,
                    reference_script=reference_script,
                )
                polish_note = f"已完成 {prov_label} 粵語→書面語潤飾與逐字時間軸對齊"
            except Exception as e:
                polish_note = f"AI 潤飾暫時失敗（已改用本機基礎字幕）：{e}"

        (jdir / "cues.json").write_text(json.dumps(cues, ensure_ascii=False, indent=2), encoding="utf-8")
        export_srt(cues, jdir / "subtitles.srt", bilingual=bilingual)

        update_job(
            job_id,
            status="ready",
            progress_text="字幕已生成，你可以修改錯字或預覽效果！",
            polish_note=polish_note,
            options=opts,
            cue_count=len(cues),
        )
    except Exception as e:
        update_job(job_id, status="error", progress_text="處理失敗", error=str(e))


def _run_burn_worker(job_id: str, render_opts: dict[str, Any]) -> None:
    jdir = job_dir(job_id)
    try:
        state = read_job(job_id)
        media = state["media"]
        if not media.get("has_video"):
            raise RuntimeError("這是純音訊檔，請下載 .srt 字幕檔。")
        cues = json.loads((jdir / "cues.json").read_text(encoding="utf-8"))
        bilingual = bool(render_opts.get("bilingual", state.get("options", {}).get("bilingual", False)))

        update_job(job_id, status="rendering", burn_progress=0, progress_text="正在準備字幕樣式並開始燒錄… 0%", error="")
        ass_path = jdir / "subtitles.ass"
        export_srt(cues, jdir / "subtitles.srt", bilingual=bilingual)
        export_ass(
            cues,
            ass_path,
            width=media["width"],
            height=media["height"],
            style_id=render_opts.get("style_id", "songti_editorial"),
            position=render_opts.get("position", "bottom"),
            size_key=render_opts.get("size_key", "md"),
            highlight_color_key=render_opts.get("highlight_color", "gold"),
            bilingual=bilingual,
        )

        src = jdir / state["input_filename"]
        out_mp4 = jdir / "output_subtitled.mp4"
        last_reported = {"pct": -1}

        def on_burn_progress(pct: int) -> None:
            if pct == 100 or pct >= last_reported["pct"] + 2:
                last_reported["pct"] = pct
                label = "正在封裝影片檔案… 99%" if pct >= 99 else f"正在燒錄高畫質 MP4… {pct}%"
                update_job(job_id, burn_progress=pct, progress_text=label)

        burn_video(
            src,
            ass_path,
            out_mp4,
            is_hdr=bool(media.get("is_hdr")),
            audio_codec=str(media.get("audio_codec") or ""),
            duration_sec=float(media.get("duration") or 0.0),
            on_progress=on_burn_progress,
        )
        out_size = out_mp4.stat().st_size
        update_job(
            job_id,
            status="done",
            burn_progress=100,
            progress_text="影片已完成！可以直接預覽或儲存到手機相簿",
            render_options=render_opts,
            output_size=out_size,
        )
    except Exception as e:
        update_job(job_id, status="ready", progress_text="燒錄失敗", error=str(e))


class StudioHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Clean concise log
        print(f"[{self.log_date_time_string()}] {fmt % args}", flush=True)

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Access-Pin, ngrok-skip-browser-warning")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_file(self, path: Path, download_name: str | None = None, content_type: str | None = None) -> None:
        if not path.exists():
            self._send_json({"error": "檔案不存在"}, 404)
            return
        file_size = path.stat().st_size
        ctype = content_type or mimetypes.guess_type(str(path))[0] or "application/octet-stream"

        range_header = self.headers.get("Range")
        start, end = 0, file_size - 1
        status = HTTPStatus.OK

        if range_header and range_header.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), file_size - 1)
                if start <= end < file_size:
                    status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        if download_name:
            encoded = urllib.parse.quote(download_name)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded}")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(262144, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except BrokenPipeError:
                    break
                remaining -= len(chunk)

    def _read_json_body(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n) if n > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _check_auth(self, parsed_query: dict[str, list[str]]) -> bool:
        pin = load_env().get("ACCESS_PIN", "").strip()
        if not pin:
            return True
        got = self.headers.get("X-Access-Pin", "").strip()
        if not got and "pin" in parsed_query:
            got = parsed_query["pin"][0].strip()
        return got == pin

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # Static frontend files (always accessible so PIN screen can render)
        if path in ("/", "/index.html"):
            return self._send_file(STATIC_DIR / "index.html", content_type="text/html; charset=utf-8")
        if path in ("/style.css", "/app.js", "/manifest.json"):
            return self._send_file(STATIC_DIR / path.lstrip("/"))

        # Lightweight public health endpoint for auto-failover portal
        if path == "/api/health":
            return self._send_json({"ok": True, "engine": os.environ.get("ENGINE_LABEL", "mac")})

        # Public config check (never exposes secrets)
        if path == "/api/config":
            env = load_env()
            pin_required = bool(env.get("ACCESS_PIN", "").strip())
            authed = self._check_auth(qs)
            provider, api_key, _ = resolve_llm_config(env)
            return self._send_json({
                "pin_required": pin_required,
                "authenticated": authed,
                "has_llm_key": bool(api_key),
                "llm_provider": provider,
                "providers": {k: {"label": v["label"], "model": v["model"]} for k, v in LLM_PROVIDERS.items()},
                "styles": {k: {"label": v["label"], "desc": v["desc"], "highlight": v["highlight"]} for k, v in STYLE_PRESETS.items()},
                "highlight_colors": HIGHLIGHT_COLORS,
            })

        if not self._check_auth(qs):
            return self._send_json({"error": "需要通行密碼"}, 401)

        m_job = re.fullmatch(r"/api/jobs/([a-f0-9]{12})", path)
        if m_job:
            jid = m_job.group(1)
            try:
                state = read_job(jid)
                cues_file = job_dir(jid) / "cues.json"
                if cues_file.exists():
                    state["cues"] = json.loads(cues_file.read_text(encoding="utf-8"))
                return self._send_json(state)
            except Exception as e:
                return self._send_json({"error": str(e)}, 404)

        m_dl = re.fullmatch(r"/api/jobs/([a-f0-9]{12})/(download-mp4|download-srt|stream-mp4|preview-frame)", path)
        if m_dl:
            jid, action = m_dl.group(1), m_dl.group(2)
            try:
                state = read_job(jid)
                jdir = job_dir(jid)
                stem = Path(state["original_name"]).stem
                if action == "download-mp4":
                    return self._send_file(jdir / "output_subtitled.mp4", download_name=f"{stem}_字幕版.mp4", content_type="video/mp4")
                if action == "stream-mp4":
                    return self._send_file(jdir / "output_subtitled.mp4", content_type="video/mp4")
                if action == "download-srt":
                    return self._send_file(jdir / "subtitles.srt", download_name=f"{stem}_字幕.srt", content_type="text/plain; charset=utf-8")
                if action == "preview-frame":
                    return self._send_file(jdir / "preview.jpg", content_type="image/jpeg")
            except Exception as e:
                return self._send_json({"error": str(e)}, 404)

        return self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/verify-pin":
            body = self._read_json_body()
            pin = load_env().get("ACCESS_PIN", "").strip()
            ok = (not pin) or (str(body.get("pin", "")).strip() == pin)
            return self._send_json({"ok": ok}, 200 if ok else 401)

        if not self._check_auth(qs):
            return self._send_json({"error": "需要通行密碼"}, 401)

        if path == "/api/settings":
            body = self._read_json_body()
            updates: dict[str, str] = {}
            if body.get("llm_provider"):
                updates["LLM_PROVIDER"] = str(body["llm_provider"]).strip()
            if body.get("llm_api_key", "").strip():
                updates["LLM_API_KEY"] = str(body["llm_api_key"]).strip()
            if "access_pin" in body:
                updates["ACCESS_PIN"] = str(body["access_pin"]).strip()
            save_env_values(updates)
            env = load_env()
            provider, api_key, _ = resolve_llm_config(env)
            return self._send_json({
                "ok": True,
                "has_llm_key": bool(api_key),
                "llm_provider": provider,
                "pin_required": bool(env.get("ACCESS_PIN", "").strip()),
            })

        # Streaming raw binary upload: POST /api/upload?filename=xxx.mp4
        if path == "/api/upload":
            orig_name = urllib.parse.unquote(qs.get("filename", ["video.mp4"])[0])
            ext = Path(orig_name).suffix.lower()
            if ext not in (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".mp3", ".m4a", ".wav"):
                ext = ".mp4"
            content_len = int(self.headers.get("Content-Length", "0"))
            if content_len <= 0:
                return self._send_json({"error": "上傳檔案為空"}, 400)

            jid = uuid.uuid4().hex[:12]
            jdir = job_dir(jid)
            jdir.mkdir(parents=True, exist_ok=True)
            input_filename = f"input{ext}"
            dst = jdir / input_filename

            remaining = content_len
            with dst.open("wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1048576, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)

            try:
                media = probe_media(dst)
            except Exception as e:
                return self._send_json({"error": f"無法讀取影片格式：{e}"}, 400)

            state = {
                "id": jid,
                "original_name": orig_name,
                "input_filename": input_filename,
                "media": media,
                "status": "uploaded",
                "progress_text": "已上傳，準備辨識字幕",
                "error": "",
                "created_at": time.time(),
            }
            write_job(jid, state)
            return self._send_json(state)

        m_act = re.fullmatch(r"/api/jobs/([a-f0-9]{12})/(transcribe|cues|preview|burn)", path)
        if m_act:
            jid, action = m_act.group(1), m_act.group(2)
            try:
                state = read_job(jid)
                body = self._read_json_body()
                jdir = job_dir(jid)

                if action == "transcribe":
                    t = threading.Thread(target=_run_transcribe_worker, args=(jid, body), daemon=True)
                    t.start()
                    return self._send_json({"ok": True, "status": "extracting"})

                if action == "cues":
                    cues = body.get("cues", [])
                    bilingual = bool(body.get("bilingual", state.get("options", {}).get("bilingual", False)))
                    (jdir / "cues.json").write_text(json.dumps(cues, ensure_ascii=False, indent=2), encoding="utf-8")
                    export_srt(cues, jdir / "subtitles.srt", bilingual=bilingual)
                    return self._send_json({"ok": True, "cue_count": len(cues)})

                if action == "preview":
                    media = state["media"]
                    if not media.get("has_video"):
                        return self._send_json({"error": "純音訊檔無法預覽畫面"}, 400)
                    cues = body.get("cues")
                    if cues is None:
                        cues = json.loads((jdir / "cues.json").read_text(encoding="utf-8"))
                    else:
                        (jdir / "cues.json").write_text(json.dumps(cues, ensure_ascii=False, indent=2), encoding="utf-8")
                    bilingual = bool(body.get("bilingual", state.get("options", {}).get("bilingual", False)))
                    ass_path = jdir / "preview.ass"
                    export_ass(
                        cues,
                        ass_path,
                        width=media["width"],
                        height=media["height"],
                        style_id=body.get("style_id", "songti_editorial"),
                        position=body.get("position", "bottom"),
                        size_key=body.get("size_key", "md"),
                        highlight_color_key=body.get("highlight_color", "gold"),
                        bilingual=bilingual,
                    )
                    # Pick midpoint of requested cue (or first cue with text)
                    cue_idx = int(body.get("cue_index", 0))
                    ts_sec = 1.0
                    if cues:
                        c = cues[min(max(0, cue_idx), len(cues) - 1)]
                        ts_sec = (c["start_ms"] + c["end_ms"]) / 2000.0
                    render_preview_frame(
                        jdir / state["input_filename"],
                        ass_path,
                        jdir / "preview.jpg",
                        timestamp_sec=ts_sec,
                        is_hdr=bool(media.get("is_hdr")),
                    )
                    return self._send_json({"ok": True, "preview_url": f"/api/jobs/{jid}/preview-frame?t={int(time.time()*1000)}"})

                if action == "burn":
                    if "cues" in body:
                        (jdir / "cues.json").write_text(json.dumps(body["cues"], ensure_ascii=False, indent=2), encoding="utf-8")
                    t = threading.Thread(target=_run_burn_worker, args=(jid, body), daemon=True)
                    t.start()
                    return self._send_json({"ok": True, "status": "rendering"})
            except Exception as e:
                return self._send_json({"error": str(e)}, 500)

        return self._send_json({"error": "Not found"}, 404)


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main() -> None:
    env = load_env()
    port = int(env.get("PORT", "8787"))
    server = ThreadingHTTPServer(("0.0.0.0", port), StudioHandler)
    lan_ip = get_lan_ip()
    print(f"\n🎬 專屬上字幕工具已啟動！", flush=True)
    print(f"   本機網址：http://localhost:{port}", flush=True)
    print(f"   家中 Wi-Fi 手機網址：http://{lan_ip}:{port}", flush=True)
    provider, api_key, _ = resolve_llm_config(env)
    print(f"   AI 潤飾 API：{'已設定 ✅ (' + provider + ')' if api_key else '尚未設定（將先用本機 OpenCC 模式）'}", flush=True)
    print(f"   通行密碼：{'已啟用 🔒' if env.get('ACCESS_PIN') else '未設定（外網分享建議在 .env 設定 ACCESS_PIN）'}\n", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止伺服器。")


if __name__ == "__main__":
    main()
