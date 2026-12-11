---
title: Subtitle Studio
emoji: 🎬
colorFrom: red
colorTo: yellow
sdk: docker
app_port: 7860
---

# 專屬字幕工作室 (Subtitle Studio)

支援 **「M1 本機極速模式 ＋ Hugging Face Spaces 24 小時雲端自動備援」** 的手機優先字幕工具：
- 零延遲時間軸（`whisper.cpp` 逐字時間戳 ＋ `ffmpeg` 氣口偵測）
- 港式粵語口語 → 繁體書面中文（支援中英夾雜、自動重點詞上色、可選英文雙語）
- 即時畫面預覽 ＋ 燒錄 `0% → 100%` 進度條 ＋ 一鍵存回手機相簿

## 本機極速啟動（Mac）
```bash
./start.sh
```
會自動啟動本機服務、鎖定 ngrok 永久固定網址，並以 `caffeinate` 防止閒置休眠。

## 24 小時雲端備援部署（Hugging Face Spaces）
1. 前往 https://huggingface.co/new-space 建立新 Space（Name 填 `subtitle-studio`，SDK 選 **Docker → Blank**，硬體選免費 **CPU basic**）。
2. 在 Space 的 **Settings → Variables and secrets** 新增 3 個 Secrets：
   - `LLM_PROVIDER` = `openrouter`
   - `LLM_API_KEY` = 你的 OpenRouter API Key
   - `ACCESS_PIN` = `0925`
3. 把本專案推上去（`.env` 已被 `.gitignore` 忽略，絕不會外洩）：
   ```bash
   git init && git add . && git commit -m "init subtitle studio"
   git remote add hf https://huggingface.co/spaces/<你的HF帳號>/subtitle-studio
   git push hf main
   ```
4. 建置完成後，把產生的 `https://<你的HF帳號>-subtitle-studio.hf.space` 填入 `docs/index.html` 的 `CLOUD_URL`，並開啟 GitHub Pages（來源選 `main` 分支的 `/docs`）。
