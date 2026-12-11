"""Core subtitle pipeline:
1. FFmpeg media probe (with iPhone rotation & HDR detection) + 16kHz mono WAV extraction
2. Whisper.cpp token-level transcription (-ojf -sow) + FFmpeg silencedetect zero-delay alignment
3. OpenCC fallback + optional Gemini API Cantonese->Traditional Written Chinese (+ optional EN + {keyword} highlight)
4. ASS styled subtitle generation (with {keyword} color tags & mobile-safe margins)
5. Single-frame real preview image + FFmpeg MP4 burn-in + SRT export
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _find_bin(preferred: str, fallback: str) -> str:
    if Path(preferred).exists():
        return preferred
    return shutil.which(fallback) or fallback


FFMPEG = os.environ.get("FFMPEG_BIN") or _find_bin("/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN") or _find_bin("/opt/homebrew/opt/ffmpeg-full/bin/ffprobe", "ffprobe")
WHISPER = os.environ.get("WHISPER_BIN") or _find_bin("/opt/homebrew/bin/whisper-cli", "whisper-cli")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL") or (
    "/Users/issacpoon/whisper-models/ggml-large-v3-turbo-q5_0.bin"
    if Path("/Users/issacpoon/whisper-models/ggml-large-v3-turbo-q5_0.bin").exists()
    else "/app/models/ggml-large-v3-turbo-q5_0.bin"
)
OPENCC = os.environ.get("OPENCC_BIN") or _find_bin("/opt/homebrew/bin/opencc", "opencc")

IS_MAC = platform.system() == "Darwin"
FONT_SERIF_ZH = "Songti TC" if IS_MAC else "Noto Serif CJK TC"
FONT_SANS_ZH = "PingFang HK" if IS_MAC else "Noto Sans CJK TC"
FONT_SERIF_EN = "PT Serif" if IS_MAC else "DejaVu Serif"
FONT_SANS_EN = "Helvetica Neue" if IS_MAC else "DejaVu Sans"

# Curated Traditional Chinese subtitle presets (macOS native + Linux Noto CJK cross-platform)
STYLE_PRESETS: dict[str, dict[str, Any]] = {
    "songti_editorial": {
        "label": "溫柔宋體",
        "desc": "文青雜誌感・白字柔和陰影",
        "font_zh": FONT_SERIF_ZH,
        "font_en": FONT_SERIF_EN,
        "bold": True,
        "primary": "#FFFFFF",
        "outline_color": "#181818",
        "outline": 1.6,
        "shadow": 2.4,
        "highlight": "#F6CE71",
        "spacing": 2.0,
    },
    "pingfang_clean": {
        "label": "清爽蘋方",
        "desc": "現代日常 Vlog・乾淨耐看",
        "font_zh": FONT_SANS_ZH,
        "font_en": FONT_SANS_EN,
        "bold": True,
        "primary": "#FFFFFF",
        "outline_color": "#161616",
        "outline": 2.0,
        "shadow": 1.8,
        "highlight": "#FFD166",
        "spacing": 1.5,
    },
    "bold_pop": {
        "label": "醒目描邊",
        "desc": "亮背景也清晰・適合重點變色",
        "font_zh": FONT_SANS_ZH,
        "font_en": FONT_SANS_EN,
        "bold": True,
        "primary": "#FFFFFF",
        "outline_color": "#121212",
        "outline": 3.8,
        "shadow": 2.2,
        "highlight": "#FFE066",
        "spacing": 1.5,
    },
    "cinema_warm": {
        "label": "電影奶油白",
        "desc": "柔和暖白・適合敘事獨白",
        "font_zh": FONT_SERIF_ZH,
        "font_en": FONT_SERIF_EN,
        "bold": True,
        "primary": "#FAF4E8",
        "outline_color": "#1A1714",
        "outline": 1.4,
        "shadow": 2.6,
        "highlight": "#F4978E",
        "spacing": 2.2,
    },
}

HIGHLIGHT_COLORS: dict[str, str] = {
    "gold": "#FFE066",
    "coral": "#FF8E72",
    "pink": "#FF9EBB",
    "mint": "#8CE99A",
    "sky": "#74C0FC",
}

SIZE_MULTIPLIERS: dict[str, float] = {
    "sm": 0.85,
    "md": 1.0,
    "lg": 1.18,
}

# Supported LLM providers (Hong Kong direct-access friendly + Gemini)
LLM_PROVIDERS: dict[str, dict[str, Any]] = {
    "openrouter": {
        "label": "OpenRouter（香港直連・免費模型）",
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "model": "qwen/qwen3-235b-a22b:free",
        "fallback_models": [
            "qwen/qwen3-32b:free",
            "deepseek/deepseek-chat-v3-0324:free",
            "openrouter/free",
        ],
        "type": "openai",
    },
    "zhipu": {
        "label": "智譜 BigModel（香港直連・GLM 永久免費）",
        "url": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        "model": "glm-4-flash",
        "type": "openai",
    },
    "groq": {
        "label": "Groq（香港直連・極速免費額度）",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "model": "qwen/qwen3-32b",
        "type": "openai",
    },
    "deepseek": {
        "label": "DeepSeek（香港直連・粵語轉書面語極佳）",
        "url": "https://api.deepseek.com/chat/completions",
        "model": "deepseek-chat",
        "type": "openai",
    },
    "gemini": {
        "label": "Google Gemini（需非香港 IP／VPN）",
        "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        "model": "gemini-2.5-flash",
        "type": "gemini",
    },
}


def hex_to_ass_color(hex_color: str, alpha: int = 0) -> str:
    """Convert #RRGGBB to ASS &HAABBGGRR& format."""
    c = hex_color.strip().lstrip("#")
    if len(c) != 6:
        c = "FFFFFF"
    rr, gg, bb = c[0:2], c[2:4], c[4:6]
    return f"&H{alpha:02X}{bb.upper()}{gg.upper()}{rr.upper()}&"


def ms_to_srt(ms: int) -> str:
    ms = max(0, int(ms))
    s, rem = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def ms_to_ass(ms: int) -> str:
    ms = max(0, int(ms))
    cs = round(ms / 10)
    s, cs = divmod(cs, 100)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def probe_media(path: Path) -> dict[str, Any]:
    cmd = [
        FFPROBE,
        "-hide_banner",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    out = subprocess.check_output(cmd, text=True)
    data = json.loads(out)
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    has_video = v_stream is not None
    width, height = 0, 0
    is_hdr = False
    if v_stream:
        width = int(v_stream.get("width") or 0)
        height = int(v_stream.get("height") or 0)
        # Detect iPhone / mobile rotation metadata
        rotation = 0
        tags = v_stream.get("tags") or {}
        if "rotate" in tags:
            try:
                rotation = int(float(tags["rotate"]))
            except ValueError:
                pass
        for sd in v_stream.get("side_data_list") or []:
            if "rotation" in sd:
                try:
                    rotation = int(float(sd["rotation"]))
                except ValueError:
                    pass
        if abs(rotation) % 180 == 90:
            width, height = height, width
        transfer = (v_stream.get("color_transfer") or "").lower()
        is_hdr = transfer in ("arib-std-b67", "smpte2084")

    return {
        "duration": float(fmt.get("duration") or 0.0),
        "has_video": has_video,
        "has_audio": a_stream is not None,
        "width": width,
        "height": height,
        "is_hdr": is_hdr,
        "audio_codec": (a_stream or {}).get("codec_name", ""),
    }


def extract_wav(src: Path, wav_out: Path) -> None:
    cmd = [
        FFMPEG,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-ar",
        "16000",
        "-ac",
        "1",
        "-c:a",
        "pcm_s16le",
        str(wav_out),
    ]
    subprocess.run(cmd, check=True)


def detect_silences(wav_path: Path) -> list[tuple[int, int]]:
    """Return list of (start_ms, end_ms) silence intervals."""
    cmd = [
        FFMPEG,
        "-hide_banner",
        "-i",
        str(wav_path),
        "-af",
        "silencedetect=noise=-35dB:d=0.18",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    silences: list[tuple[int, int]] = []
    cur_start: int | None = None
    for line in proc.stderr.splitlines():
        m_start = re.search(r"silence_start:\s*([0-9.]+)", line)
        if m_start:
            cur_start = int(round(float(m_start.group(1)) * 1000))
        m_end = re.search(r"silence_end:\s*([0-9.]+)", line)
        if m_end and cur_start is not None:
            silences.append((cur_start, int(round(float(m_end.group(1)) * 1000))))
            cur_start = None
    return silences


def run_whisper(wav_path: Path, out_prefix: Path, language: str = "yue") -> Path:
    """Run whisper.cpp with token timestamps; try Metal GPU first, fallback to CPU (-ng)."""
    init_prompt = (
        "以下係香港廣東話自然口語，可能會夾雜英文詞彙，請保留英文單字。"
        if language == "yue"
        else "以下是自然中文口語，可能夾雜英文詞彙。"
    )
    base_cmd = [
        WHISPER,
        "-m",
        WHISPER_MODEL,
        "-f",
        str(wav_path),
        "-l",
        language,
        "--prompt",
        init_prompt,
        "-sow",
        "-ojf",
        "-of",
        str(out_prefix),
    ]
    # Try GPU first on macOS M1; on Linux CPU or if Metal fails, use CPU threads cleanly
    if not IS_MAC:
        threads = str(max(2, os.cpu_count() or 2))
        cpu_cmd = [WHISPER, "-ng", "-t", threads, "-bs", "2", "-bo", "2"] + base_cmd[1:]
        res = subprocess.run(cpu_cmd, capture_output=True, text=True)
        json_path = Path(f"{out_prefix}.json")
        if res.returncode != 0 or not json_path.exists():
            raise RuntimeError(f"Whisper 辨識失敗：{res.stderr[-400:]}")
        return json_path

    res = subprocess.run(base_cmd, capture_output=True, text=True)
    json_path = Path(f"{out_prefix}.json")
    if res.returncode != 0 or not json_path.exists():
        cpu_cmd = [WHISPER, "-ng", "-t", "6", "-bs", "2", "-bo", "2"] + base_cmd[1:]
        res2 = subprocess.run(cpu_cmd, capture_output=True, text=True)
        if res2.returncode != 0 or not json_path.exists():
            raise RuntimeError(f"Whisper 辨識失敗：{res2.stderr[-400:]}")
    return json_path


def opencc_convert(text: str, config: str = "s2hk.json") -> str:
    if not text.strip():
        return text
    return subprocess.check_output(
        [OPENCC, "-c", config],
        input=text,
        text=True,
    )


def build_aligned_cues(
    whisper_json_path: Path,
    silences: list[tuple[int, int]],
    target_script: str = "trad",
    max_chars: int = 16,
) -> list[dict[str, Any]]:
    """Build zero-delay cues from Whisper token-level offsets + silence boundaries."""
    data = json.loads(whisper_json_path.read_text(encoding="utf-8"))
    raw_tokens: list[dict[str, Any]] = []

    for seg in data.get("transcription", []):
        seg_toks = [
            tok for tok in seg.get("tokens", [])
            if tok.get("text") and not tok.get("text", "").startswith("[_")
        ]
        for idx_t, tok in enumerate(seg_toks):
            offsets = tok.get("offsets") or {}
            t0 = int(offsets.get("from", 0))
            t1 = int(offsets.get("to", t0))
            raw_tokens.append({
                "text": tok["text"],
                "from": t0,
                "to": max(t0, t1),
                "seg_end": idx_t == len(seg_toks) - 1,
            })

    if not raw_tokens:
        return []

    def has_silence_between(t_a: int, t_b: int) -> bool:
        for s0, s1 in silences:
            # Silence falls inside or spans the gap between two tokens
            if s0 >= t_a - 80 and s1 <= t_b + 80 and (s1 - s0) >= 180:
                return True
            if s0 <= t_a + 40 and s1 >= t_b - 40 and (s1 - s0) >= 180:
                return True
        return False

    punct_break = set("，。？！、,?!;；：:")
    cues: list[dict[str, Any]] = []
    buf: list[dict[str, Any]] = []

    def flush_buf() -> None:
        nonlocal buf
        if not buf:
            return
        # Strip leading/trailing pure punctuation tokens from display, keep speech bounds
        speech_toks = [t for t in buf if t["text"].strip() and t["text"].strip() not in punct_break]
        if not speech_toks:
            buf = []
            return
        text = "".join(t["text"] for t in buf).strip()
        text = re.sub(r"^[，。、,\s]+", "", text)
        text = re.sub(r"[，。、,\s]+$", "", text)
        if not text:
            buf = []
            return
        start_ms = speech_toks[0]["from"]
        end_ms = max(speech_toks[-1]["to"], start_ms + 300)
        # Clamp end_ms before any silence that starts cleanly after speech
        cues.append({
            "id": len(cues) + 1,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "raw": text,
            "text": text,
            "en": "",
        })
        buf = []

    for tok in raw_tokens:
        txt = tok["text"]
        if buf:
            prev = buf[-1]
            gap = tok["from"] - prev["to"]
            cur_len = sum(len(x["text"].strip()) for x in buf)
            is_pause = gap >= 260 or has_silence_between(prev["to"], tok["from"])
            if is_pause and cur_len >= 3:
                flush_buf()
            elif cur_len >= max_chars and txt.strip() not in punct_break:
                flush_buf()

        buf.append(tok)
        stripped = txt.strip()
        if stripped and stripped[-1] in punct_break:
            cur_len = sum(len(x["text"].strip()) for x in buf)
            # Break on major punctuation or when clause already has enough substance
            if stripped[-1] in "。？！?!" or cur_len >= 6:
                flush_buf()
        elif tok.get("seg_end"):
            cur_len = sum(len(x["text"].strip()) for x in buf)
            if cur_len >= 4:
                flush_buf()

    flush_buf()

    # Merge ultra-short stray fragments (< 3 chars and < 500ms) with neighbor
    merged: list[dict[str, Any]] = []
    for c in cues:
        if (
            merged
            and len(c["text"]) <= 2
            and (c["start_ms"] - merged[-1]["end_ms"]) < 250
            and len(merged[-1]["text"]) + len(c["text"]) <= max_chars + 2
        ):
            merged[-1]["end_ms"] = c["end_ms"]
            merged[-1]["text"] += c["text"]
            merged[-1]["raw"] += c["raw"]
        else:
            merged.append(c)

    # Fix any tiny timestamp overlap & enforce clean ordering
    cc_cfg = "s2hk.json" if target_script == "trad" else "t2s.json"
    for i, c in enumerate(merged):
        c["id"] = i + 1
        c["text"] = opencc_convert(c["text"], cc_cfg).strip()
        if i > 0 and c["start_ms"] < merged[i - 1]["end_ms"]:
            mid = (merged[i - 1]["end_ms"] + c["start_ms"]) // 2
            merged[i - 1]["end_ms"] = max(merged[i - 1]["start_ms"] + 150, mid)
            c["start_ms"] = merged[i - 1]["end_ms"] + 10
        if c["end_ms"] <= c["start_ms"]:
            c["end_ms"] = c["start_ms"] + 400

    return merged


def polish_cues_with_llm(
    cues: list[dict[str, Any]],
    api_key: str,
    provider: str = "openrouter",
    model_override: str = "",
    target_script: str = "trad",
    bilingual: bool = False,
    auto_highlight: bool = False,
    reference_script: str = "",
) -> tuple[list[dict[str, Any]], str]:
    """Rewrite spoken Cantonese/Mandarin cues into crisp written Chinese (+ optional EN & {highlights}).
    Supports OpenRouter, Zhipu GLM, Groq, DeepSeek, and Gemini. Preserves exact millisecond timestamps!
    """
    if not api_key or not cues:
        return cues, "skipped_no_key"

    prov_cfg = LLM_PROVIDERS.get(provider, LLM_PROVIDERS["openrouter"])
    model = model_override.strip() or prov_cfg["model"]

    script_label = "繁體中文（香港／通用優雅書面語）" if target_script == "trad" else "简体中文（自然书面语）"
    highlight_rule = (
        "4. 重點詞上色：在約 30%～40% 較有情緒或關鍵資訊的句子裡，將 1 個最重要的關鍵詞（2～5 字）用花括號包起來，例如「這裡沒有馬路，只有{貓路}」。不要每句都標，保持克制好看。\n"
        if auto_highlight
        else "4. 不要使用花括號 {} 標記任何詞語。\n"
    )
    en_rule = (
        '5. 同時為每一條提供簡潔自然的單行英文翻譯，放在 `"en"` 欄位（自然 Vlog／雜誌口吻，不用破折號 —，盡量不超過 48 字元）。\n'
        if bilingual
        else '5. `"en"` 欄位一律回傳空字串 `""`。\n'
    )
    ref_block = (
        f"\n以下是講者提供的參考讀稿（請優先參考裡面的專有名詞、地名與原意，修正語音辨識同音錯字）：\n{reference_script.strip()}\n"
        if reference_script.strip()
        else ""
    )

    prompt = (
        f"你是一位專業的華語短片字幕編輯。請將以下從粵語／口語語音辨識出來的字幕逐條潤飾為「{script_label}」。\n"
        "嚴格規則：\n"
        f"1. 必須回傳與輸入**完全相同數量**（共 {len(cues)} 條）與相同 `id` 的 JSON 陣列，絕對不可合併、拆分或增刪條目，確保時間軸零偏移。\n"
        "2. 講者是香港人，常用粵語口語並夾雜英文單詞。請將粵語口語（如 嘅、呢度、咁、淨係、唔、佢哋、喺、行咗 等）自然轉為流暢、溫暖的書面中文；如果辨識結果把原本說的英文單詞誤寫成奇怪的中文諧音，請依上下文還原成正確英文單詞，並修正同音錯字。\n"
        "3. 每句保持精簡適合手機閱讀（通常不超過 16～18 個中文字），句尾不要加多餘句號或逗號（問號？或冒號：可保留）。\n"
        f"{highlight_rule}"
        f"{en_rule}"
        f"{ref_block}\n"
        "請只輸出純 JSON 陣列，不要任何解釋文字或思考過程，格式如下：\n"
        '[{"id": 1, "text": "...", "en": "..."}]\n\n'
        "待潤飾字幕：\n"
        + json.dumps([{"id": c["id"], "text": c["text"]} for c in cues], ensure_ascii=False)
    )

    models_to_try = [model]
    if not model_override.strip():
        models_to_try.extend(prov_cfg.get("fallback_models", []))

    body = None
    last_err: Exception | None = None
    for cand_model in models_to_try:
        if prov_cfg["type"] == "gemini":
            url = f"{prov_cfg['url']}?key={api_key}"
            payload: dict[str, Any] = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
            }
            headers = {"Content-Type": "application/json"}
        else:
            url = prov_cfg["url"]
            payload = {
                "model": cand_model,
                "temperature": 0.25,
                "messages": [
                    {"role": "system", "content": "You are a precise Chinese subtitle editor. Output ONLY a valid JSON array with no markdown or extra commentary."},
                    {"role": "user", "content": prompt},
                ],
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "SubtitleStudio/1.0",
            }
            if provider == "openrouter":
                headers["HTTP-Referer"] = "http://localhost:8787"
                headers["X-Title"] = "Subtitle Studio"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                break
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            last_err = RuntimeError(f"{provider} ({cand_model}) API 錯誤 (HTTP {e.code})：{err_body[:220]}")
            if e.code in (400, 404, 429, 502, 503):
                continue
            raise last_err from e
        except Exception as e:
            last_err = RuntimeError(f"無法連線到 {provider} API：{e}")
            continue

    if body is None:
        raise last_err or RuntimeError(f"{provider} API 呼叫失敗")

    if prov_cfg["type"] == "gemini":
        candidates = body.get("candidates") or []
        if not candidates:
            raise RuntimeError("Gemini API 未回傳結果")
        raw_text = candidates[0]["content"]["parts"][0]["text"].strip()
    else:
        choices = body.get("choices") or []
        if not choices:
            raise RuntimeError(f"{provider} API 未回傳結果")
        raw_text = str(choices[0]["message"].get("content") or "").strip()

    # Strip <think>...</think> blocks (e.g. Qwen3 reasoning) and markdown code fences
    raw_text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.S).strip()
    raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
    raw_text = re.sub(r"\s*```$", "", raw_text)
    # Extract the JSON array cleanly if surrounded by stray text
    m_arr = re.search(r"\[.*\]", raw_text, flags=re.S)
    if m_arr:
        raw_text = m_arr.group(0)
    parsed = json.loads(raw_text)

    by_id = {int(item["id"]): item for item in parsed if isinstance(item, dict) and "id" in item}
    cc_cfg = "s2hk.json" if target_script == "trad" else "t2s.json"
    updated: list[dict[str, Any]] = []
    for c in cues:
        item = by_id.get(c["id"])
        new_c = dict(c)
        if item and item.get("text"):
            new_c["text"] = opencc_convert(str(item["text"]).strip(), cc_cfg).strip()
            new_c["en"] = str(item.get("en") or "").strip() if bilingual else ""
        updated.append(new_c)
    return updated, f"{provider}_ok"


def export_srt(cues: list[dict[str, Any]], srt_path: Path, bilingual: bool = False) -> None:
    blocks: list[str] = []
    for idx, c in enumerate(cues, 1):
        # Strip {highlight} markers in plain SRT
        zh = re.sub(r"[{}]", "", c.get("text", "")).strip()
        en = c.get("en", "").strip()
        if not zh and not en:
            continue
        lines = [str(idx), f"{ms_to_srt(c['start_ms'])} --> {ms_to_srt(c['end_ms'])}", zh]
        if bilingual and en:
            lines.append(en)
        blocks.append("\n".join(lines))
    srt_path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def _format_ass_text(text: str, highlight_ass_color: str, primary_ass_color: str) -> str:
    """Convert {keyword} into ASS inline highlight color tags and escape ASS specials."""
    escaped = text.replace("\\", r"\\").replace("\n", r"\N")
    def repl(m: re.Match[str]) -> str:
        inner = m.group(1)
        return f"{{\\c{highlight_ass_color}}}{inner}{{\\c{primary_ass_color}}}"
    return re.sub(r"\{([^{}]+)\}", repl, escaped)


def export_ass(
    cues: list[dict[str, Any]],
    ass_path: Path,
    width: int,
    height: int,
    style_id: str = "songti_editorial",
    position: str = "bottom",
    size_key: str = "md",
    highlight_color_key: str = "gold",
    bilingual: bool = False,
) -> None:
    preset = STYLE_PRESETS.get(style_id, STYLE_PRESETS["songti_editorial"])
    is_portrait = height > width
    base_scale = SIZE_MULTIPLIERS.get(size_key, 1.0)

    # Responsive font size matching Filmora ~36pt feel on both 9:16 and 16:9
    if is_portrait:
        zh_size = int(round(width * 0.048 * base_scale))  # ~52px on 1080w
        margin_v = int(round(height * 0.14)) if position == "bottom" else 0
    else:
        zh_size = int(round(height * 0.056 * base_scale))  # ~60px on 1080h
        margin_v = int(round(height * 0.08)) if position == "bottom" else 0

    en_size = max(18, int(round(zh_size * 0.62)))
    margin_lr = int(round(width * 0.095))  # ~9.5% safe margin left & right
    alignment = 5 if position == "center" else 2

    primary_ass = hex_to_ass_color(preset["primary"], 0)
    outline_ass = hex_to_ass_color(preset["outline_color"], 25)
    back_ass = hex_to_ass_color("#000000", 110)
    highlight_hex = HIGHLIGHT_COLORS.get(highlight_color_key, preset["highlight"])
    highlight_ass = hex_to_ass_color(highlight_hex, 0)
    en_color_ass = hex_to_ass_color("#F2EEE6", 0)

    bold_flag = -1 if preset.get("bold", True) else 0
    scale_factor = max(width, height) / 1080.0
    outline_px = round(preset["outline"] * min(1.5, max(0.7, scale_factor)), 2)
    shadow_px = round(preset["shadow"] * min(1.5, max(0.7, scale_factor)), 2)
    spacing = preset.get("spacing", 1.5)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 1
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{preset['font_zh']},{zh_size},{primary_ass},{primary_ass},{outline_ass},{back_ass},{bold_flag},0,0,0,100,100,{spacing},0,1,{outline_px},{shadow_px},{alignment},{margin_lr},{margin_lr},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events: list[str] = []
    for c in cues:
        zh = c.get("text", "").strip()
        en = c.get("en", "").strip()
        if not zh and not en:
            continue
        start = ms_to_ass(c["start_ms"])
        end = ms_to_ass(c["end_ms"])
        line = _format_ass_text(zh, highlight_ass, primary_ass)
        if bilingual and en:
            en_esc = en.replace("\\", r"\\").replace("{", "").replace("}", "")
            line += f"\\N{{\\fn{preset['font_en']}\\fs{en_size}\\b0\\i1\\fsp0.5\\c{en_color_ass}}}{en_esc}"
        events.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{line}")

    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


def _escape_ass_path(path: Path) -> str:
    # Escape characters significant to ffmpeg filtergraph parser
    s = str(path)
    return s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _build_burn_vf(ass_path: Path, is_hdr: bool) -> str:
    ass_filter = f"ass='{_escape_ass_path(ass_path)}'"
    if is_hdr:
        return (
            "zscale=t=linear:npl=203,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=mobius:desat=0,zscale=t=bt709:m=bt709:r=tv,"
            f"format=yuv420p,eq=saturation=1.08,{ass_filter}"
        )
    return f"format=yuv420p,{ass_filter}"


def render_preview_frame(
    video_path: Path,
    ass_path: Path,
    out_jpg: Path,
    timestamp_sec: float,
    is_hdr: bool = False,
) -> None:
    """Render a single JPEG frame with burned-in ASS subtitles for instant mobile preview."""
    vf = _build_burn_vf(ass_path, is_hdr)
    cmd = [
        FFMPEG,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, timestamp_sec):.3f}",
        "-copyts",
        "-i",
        str(video_path),
        "-vf",
        vf,
        "-frames:v",
        "1",
        "-q:v",
        "3",
        str(out_jpg),
    ]
    subprocess.run(cmd, check=True)


def burn_video(
    video_path: Path,
    ass_path: Path,
    out_mp4: Path,
    is_hdr: bool = False,
    audio_codec: str = "",
    duration_sec: float = 0.0,
    on_progress: Any = None,
) -> None:
    vf = _build_burn_vf(ass_path, is_hdr)
    audio_args = ["-c:a", "copy"] if audio_codec == "aac" else ["-c:a", "aac", "-b:a", "192k", "-ar", "44100"]
    cmd = [
        FFMPEG,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostats",
        "-progress",
        "pipe:1",
        "-i",
        str(video_path),
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-profile:v",
        "high",
        "-level",
        "4.1",
        *audio_args,
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    last_pct = -1
    if proc.stdout:
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_us=") and duration_sec > 0:
                val = line.split("=", 1)[1]
                if val.isdigit():
                    cur_sec = int(val) / 1_000_000.0
                    pct = min(99, max(0, int((cur_sec / duration_sec) * 100)))
                    if pct != last_pct:
                        last_pct = pct
                        if on_progress:
                            on_progress(pct)
            elif line == "progress=end":
                if on_progress:
                    on_progress(100)

    stderr_text = proc.stderr.read() if proc.stderr else ""
    ret = proc.wait()
    if ret != 0:
        raise RuntimeError(f"影片燒錄失敗：{stderr_text[-300:]}")
    if on_progress and last_pct < 100:
        on_progress(100)
