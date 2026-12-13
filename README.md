# velogrip-publisher

<div dir="rtl">

בוט שהופך קליפ רכיבה לריל לאינסטגרם, עם כתוביות, ומפרסם אותו ל-@velogripmtb אחרי אישור. כל הכלים רצים בתוך Docker. הפרטים המלאים נמצאים ב-[CLAUDE.md](CLAUDE.md).

## התקנה ב-VPS (פעם אחת)

</div>

```bash
git clone https://github.com/andreyshindler/velogrip-publisher.git && cd velogrip-publisher
cp .env.example .env && chmod 600 .env        # fill in the tokens
docker compose build                          # ~10 min the first time (compiles whisper.cpp)
docker compose run --rm reels download-models # ~550 MB into ./models
docker compose run --rm reels doctor
```

<div dir="rtl">

כדי שה-AI יערוך, צריך להריץ ב-VPS את `claude setup-token` ולהעתיק את הטוקן ל-`CLAUDE_CODE_OAUTH_TOKEN` בקובץ `.env`. בלי הטוקן אפשר להריץ עם `--editor auto`, שחותך אוטומטית בלי AI.

## יצירת ריל משורת הפקודה

</div>

```bash
mkdir -p jobs/in && cp ~/clip.mp4 jobs/in/
docker compose run --rm reels reel /app/jobs/in/clip.mp4 --prompt "ריל של 20 שניות עם כתוביות"
# → jobs/out/<job>.mp4 + jobs/out/<job>.json (caption, hashtags, plan)
```

<div dir="rtl">

אפשרויות: `--music track.mp3`, `--max-seconds 30`, `--language auto`, `--editor auto`, `--keep` (משאיר את תיקיית העבודה לבדיקה), ולינק במקום קובץ (yt-dlp). תיקיית העבודה נמחקת בסוף כל ריצה, גם כשיש שגיאה.

</div>
