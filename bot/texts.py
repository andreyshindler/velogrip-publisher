"""Everything the bot says (Hebrew)."""

HELP = """🚵 שלום! אני הבוט של VeloGrip לרילס.

שלח לי סרטון רכיבה (או לינק), ואפשר לכתוב הנחיה בכיתוב של הסרטון, למשל:
"ריל של 20 שניות, כתוביות, תתמקד בקפיצה"

אני אתמלל, אבחר את הרגעים הטובים, אוסיף כתוביות וכותרת, ואחזיר טיוטה עם כפתורים:
✅ פרסם · 🕒 תזמן · ✏️ ערוך כיתוב · 🔁 ערוך שוב · 🗑️ מחק

פקודות:
/status  מה בעבודה ומה מתוזמן
/cancel  ביטול הפעולה שמחכה לתשובה שלך
/deploy  עדכון הבוט לגרסה האחרונה מ-GitHub
/version הגרסה שרצה עכשיו"""

STAGES = {
    "queued": "⏳ בתור…",
    "download": "⬇️ מוריד את הסרטון…",
    "transcribe": "📝 מתמלל את הדיבור…",
    "frames": "🖼️ סורק את הצילומים…",
    "plan": "🧠 בוחר את הרגעים הטובים…",
    "cut": "✂️ חותך וממסגר ל-9:16…",
    "render": "🎬 מרנדר כתוביות ואנימציה…",
    "container": "📤 מכין העלאה לאינסטגרם…",
    "upload": "📤 מעלה את הסרטון לאינסטגרם…",
    "processing": "⏳ אינסטגרם מעבד את הסרטון…",
    "publish": "🚀 מפרסם…",
}

PROGRESS_STEP = "שלב {n} מתוך {total} · ⏱️ {elapsed}"

QUEUED = "⏳ קיבלתי. בתור, מקום {pos}."
QUEUED_FIRST = "⏳ קיבלתי, מתחיל לעבוד."
TOO_BIG = ("😕 הקובץ גדול מ-{limit}MB, וטלגרם לא נותן לבוט להוריד אותו.\n"
           "אפשר לשלוח לינק (Drive / יוטיוב / אינסטגרם), או להפעיל את שרת ה-Bot API המקומי (ראה README).")
DOWNLOAD_FAILED = "😕 לא הצלחתי להוריד את הקובץ מטלגרם: {error}"
LOW_RES = ("⚠️ הסרטון הגיע ב-{width}x{height}, אז הרילס ייצא פחות חד. ממשיך בכל זאת.\n"
           "אם המקור איכותי יותר, שלח אותו כקובץ (📎 ← File) ולא כסרטון: טלגרם דוחס סרטונים רגילים.")
PIPELINE_FAILED = "❌ משהו נכשל:\n{error}"
REVISE_FAILED = "❌ העריכה החוזרת נכשלה, הטיוטה הקודמת עדיין בתוקף:\n{error}"
NOT_VIDEO = "שלח סרטון, לינק לסרטון, או /help"

DRAFT = "🎬 טיוטה{rev} · {duration:.0f} שניות{made}\n{summary}\n\n📝 הכיתוב לאינסטגרם:\n{caption}"
MADE_IN = " · ⏱️ הוכנה ב-{elapsed}"
ASK_CAPTION = "✏️ שלח את הכיתוב החדש (הודעה אחת). הכיתוב הנוכחי, להעתקה:"
CAPTION_SAVED = "✅ הכיתוב עודכן:\n\n{caption}"
ASK_FEEDBACK = "🔁 מה לשנות? למשל: \"תקצר את ההתחלה\", \"בלי כותרת\", \"כתוביות למעלה\", \"רק את הקפיצה השנייה\""
ASK_SCHEDULE = "🕒 מתי לפרסם? למשל: 19:00 · מחר 19:00 · שישי 8:30 · 14/12 19:00 · בעוד 2 שעות"
SCHEDULED = "🕒 מתוזמן ל{when}. הריל יפורסם אוטומטית."
UNSCHEDULED = "↩️ התזמון בוטל. הטיוטה עדיין כאן."
CONFIRM = "לפרסם עכשיו ב-@velogripmtb?\n\n{caption}"
PUBLISHED = "✅ פורסם!\n{link}"
PUBLISH_FAILED = "❌ הפרסום נכשל, הטיוטה נשמרה ואפשר לנסות שוב:\n{error}"
SCHEDULE_MISSED = "⏰ הבוט היה כבוי בזמן שנקבע ({when}), מפרסם עכשיו."
DELETED = "🗑️ הטיוטה נמחקה."
GONE = "הטיוטה הזו כבר לא קיימת"
BUSY = "רגע, אני עוד עובד על זה"
CANCELLED = "בוטל."
NOTHING_TO_CANCEL = "אין כרגע שום דבר שמחכה לתשובה."
RESTARTED_DRAFT = "🔄 הבוט הופעל מחדש. הטיוטה הזו עדיין זמינה:"
RESTARTED_LOST = "🔄 הבוט הופעל מחדש באמצע עבודה על סרטון, והעבודה אבדה. שלח אותו שוב."
RESTARTED_PUBLISHING = ("⚠️ הבוט הופעל מחדש באמצע פרסום. בדוק באינסטגרם אם הריל עלה לפני שמפרסמים שוב.")
STATUS_EMPTY = "😴 אין כרגע עבודות."

BTN_PUBLISH = "✅ פרסם עכשיו"
BTN_SCHEDULE = "🕒 תזמן"
BTN_UNSCHEDULE = "❌ בטל תזמון"
BTN_CAPTION = "✏️ ערוך כיתוב"
BTN_REEDIT = "🔁 ערוך שוב"
BTN_DELETE = "🗑️ מחק"
BTN_YES = "✅ כן, לפרסם"
BTN_NO = "↩️ לא"

DEPLOY_CONFIRM = ("🚀 לעדכן את הבוט לגרסה האחרונה ב-GitHub (main)?\n"
                  "גרסה נוכחית: {version}\nהבוט יופעל מחדש, הבנייה לוקחת כמה דקות.{busy}")
DEPLOY_BUSY_WARNING = "\n\n⚠️ יש עכשיו עבודה על סרטון. היא תיקטע ותצטרך לשלוח אותו שוב."
DEPLOY_NOT_INSTALLED = ("ה-deploy האוטומטי עוד לא מותקן ב-VPS. הרץ שם פעם אחת:\n"
                        "sudo deploy/install.sh")
DEPLOY_RUNNING = "⏳ deploy כבר רץ, אעדכן כשיסתיים."
DEPLOY_STARTED = "🚀 deploy התחיל: מושך מ-GitHub, בונה ומפעיל מחדש. אעדכן כשיסתיים."
DEPLOY_OK = "✅ deploy הצליח: {old} ← {new}\n{commits}"
DEPLOY_AUTO = "🔄 עדכון אוטומטי אחרי merge ל-main: {old} ← {new}\n{commits}"
DEPLOY_UPTODATE = "✅ הבוט כבר בגרסה האחרונה ({old})."
DEPLOY_FAILED = "❌ deploy נכשל: {message}\nהגרסה הקודמת ({old}) ממשיכה לרוץ.\n\n{log}"
VERSION = "🏷️ גרסה: {version}"
BTN_DEPLOY = "🚀 כן, לעדכן"
