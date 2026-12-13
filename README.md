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

## הבוט

1. יוצרים בוט אצל [@BotFather](https://t.me/BotFather) ומעתיקים את הטוקן ל-`TELEGRAM_BOT_TOKEN`.
2. את ה-user id המספרי שלך מקבלים מ-[@userinfobot](https://t.me/userinfobot) ושמים ב-`TELEGRAM_ALLOWED_USER_ID`. צריך מספר אחד בדיוק, אחרת הבוט לא יעלה. הבוט עונה רק למשתמש הזה, ורק בצ'אט פרטי. לכל אחד אחר הוא לא עונה בכלל, ואם מוסיפים אותו לקבוצה הוא יוצא ממנה מיד.
   * מומלץ גם: ב-@BotFather, להריץ `/setjoingroups`, לבחור את הבוט וללחוץ Disable, כדי שבכלל לא יהיה אפשר להוסיף אותו לקבוצות.
3. מפעילים:

</div>

```bash
docker compose up -d bot
docker compose logs -f bot
```

<div dir="rtl">

שולחים לבוט סרטון, ואפשר לכתוב הנחיה בכיתוב של הסרטון. הבוט מחזיר טיוטה עם כפתורים: ✅ פרסם (עם אישור), 🕒 תזמן, ✏️ ערוך כיתוב, 🔁 ערוך שוב, 🗑️ מחק. אחרי פרסום או מחיקה, תיקיית העבודה נמחקת. טיוטה שלא אושרה נמחקת אחרי 72 שעות.

**קבצים מעל 20MB:** בוט רגיל לא יכול להוריד אותם מטלגרם. אפשר לשלוח לינק במקום, או להפעיל את שרת ה-Bot API המקומי. איך מפעילים אותו כתוב ב-`.env.example`, ואז מריצים `docker compose --profile bigfiles up -d`.

## עדכון אוטומטי (deploy)

מתקינים פעם אחת ב-VPS, מתוך תיקיית הפרויקט. הקוד צריך להיות על `main`, בלי שינויים מקומיים:

</div>

```bash
sudo deploy/install.sh
```

<div dir="rtl">

מעכשיו, כל merge ל-`main` מותקן ב-VPS תוך כשתי דקות, והבוט שולח הודעה עם רשימת השינויים. אם הבנייה נכשלת או שהבוט החדש לא עולה, הגרסה הקודמת חוזרת אוטומטית ותקבל הודעה עם הסיבה. בנוסף:

* `/deploy`: עדכון מיידי, או ניסיון חוזר לגרסה שנכשלה.
* `/version`: מראה איזו גרסה רצה עכשיו.
* הלוג של הריצה האחרונה: `run/deploy/deploy.log`.
* כיבוי העדכון האוטומטי: `sudo systemctl disable --now velogrip-deploy-poll.timer`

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
