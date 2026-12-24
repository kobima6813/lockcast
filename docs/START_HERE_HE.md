# התחלה מהירה עם lockcast

lockcast בודק מיגרציית PostgreSQL לפני שהיא רצה בייצור. הוא מעריך כמה זמן נעילות יעכבו את התעבורה, ומסמן פקודות שעלולות למחוק או לדרוס נתונים. גרסה זו היא `0.12.0`.

הכלי מיועד למפתחים שמריצים `lockcast check` ב־CI, ולמפעילים שמחברים סוכן AI דרך `lockcast gate` או `lockcast mcp`. הסוכן שולח SQL בלבד. רק תהליך פריסה מהימן מחזיק בהרשאות הכתיבה.

**שינוי התנהגות.** `check` וה־GitHub Action מחזירים כעת קוד יציאה 1 על פקודות כמו `DROP TABLE`, `DROP COLUMN`, `TRUNCATE` ו־`DELETE` בלי `WHERE`, ש־0.11.5 דיווחה עליהן כבטוחות. משימות CI קיימות עלולות להתחיל להיכשל.

## התקנה

נדרשים Python 3.10 ומעלה ו־PostgreSQL. ההדגמה והבדיקות המקומיות נבדקו על Linux. לקוחות MCP של צד שלישי, Windows ו־macOS לא נבדקו עם הממשק החדש.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'lockcast[agent]==0.12.0'
lockcast --version
```

מהעץ של המאגר אפשר להתקין כך:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[agent,test]' pyyaml
lockcast --version
```

ודאו שמופיעה הגרסה `0.12.0`.

## הדגמה מקומית

ההדגמה מקימה שני שרתים זמניים ומשתמשת רק בהזמנות שהיא יוצרת. אין צורך בחשבון ענן, ברישיון Team, במפתח API או בגישה למסד קיים. הריצו מתוך שורש המאגר, כמשתמש שאינו root. אם כלי השרת אינם ב־PATH, הגדירו `PGBIN`.

```bash
python repro/agent_demo.py
```

סוכן מתוסרט מציע `DELETE FROM orders;` בתגובה לבקשה “Clear all orders from the shop”. הלקוח ושרת ה־MCP משתמשים בפרוטוקול stdio.

| מה רץ | תוצאה צפויה |
|---|---|
| מחיקה ישירה בחנות הראשונה | נשארות 0 מתוך 2,000 הזמנות |
| אותה מחיקה דרך השער | `block` ונשארות 2,000 הזמנות |
| הוספת עמודה שיכולה להישאר ריקה | `allow` והעמודה מתווספת בחנות השנייה |

החלופה למחיקה מוסיפה עמודת זמן ריקה לצורך סימון בעתיד. היא אינה מסמנת הזמנות, אינה מוחקת אותן ואינה מוחלת על החנות.

## בדיקת מפתחים

כאשר תקציב הנעילה נשמר ואין כשל אחר, בדיקה של קובץ יחיד יכולה להסתיים ב־`SAFE` וקוד 0 עם אזהרת `update-advisory`. דוגמאות לכך הן השמה פשוטה תחת סינון לפי עמודה, או מילוי ראשון של עמודה חדשה וריקה. כתיבה גורפת לעמודה קיימת נשארת מסוכנת.

```bash
lockcast check change.sql --profile "$LOCKCAST_PROFILE" --twin-dsn "$LOCKCAST_TWIN_DSN" --budget 1s
lockcast check change.sql --profile "$LOCKCAST_PROFILE" --twin-dsn "$LOCKCAST_TWIN_DSN" --budget 1s --strict-updates
```

`--strict-updates` מחזיר את מדיניות העדכונים השמרנית. הדגל `--strict` מיועד בנפרד לגבול העליון של תחזית הנעילה. ההקלות חלות רק על בדיקות מפתחים. ב־`gate` וב־MCP פקודות `UPDATE` ממשיכות להיעצר.

## חיבור לסוכן

**בהפעלה מול מסד אמיתי יש לחייב אימות חי.** תהליך מהימן של המפעיל מריץ את השער. רק הוא מקבל חיבור לקריאת הסכמה. אין לשים סיסמאות בשורת הפקודה, בתצורת לקוח שהסוכן יכול לקרוא או בשיחה. השתמשו בחשבון נפרד ובקובצי שירות וסיסמאות פרטיים של libpq.

- `shop_observer` מצביע למסד היעד עם הרשאות קריאה בלבד.
- `shop_twin` מצביע לשרת ניסוי מבודד ונפרד באותה גרסה ראשית עם הרשאת יצירת מסדים.

```bash
export LOCKCAST_SCHEMA_DSN='service=shop_observer'
export LOCKCAST_TWIN_DSN='service=shop_twin'
export LOCKCAST_PROFILE="$PWD/shop.profile.json"
lockcast profile --dsn "$LOCKCAST_SCHEMA_DSN" --redact all -o "$LOCKCAST_PROFILE"
printf '%s\n' 'ALTER TABLE orders ADD COLUMN tags text[];' | lockcast gate --require-schema-check --budget 1s
lockcast mcp --require-schema-check --budget 1s
```

לקוח MCP מפעיל את הפקודה האחרונה. הכלי היחיד, `check_migration`, מקבל רק `sql`. אפשר גם להגדיר `--schema-dsn` במקום משתנה הסביבה. [מדריך החיבור](AGENT_GATE.md) כולל תצורה וחוזה פלט.

| מצב | תוצאה |
|---|---|
| `verified` | הסכמה שנאספה התאימה בעת הבדיקה |
| `changed` | הבקשה נעצרת. צרו פרופיל מחדש ובדקו שוב |
| `unavailable` | הבקשה נעצרת אם האימות נכשל, או אם החיבור חסר ונדרש אימות |
| `not-configured` | בלי חיבור ובלי דרישת אימות אפשר לקבל אישור על העותק בלבד. מצב לא מקוון עדיין עלול לאשר פרופיל ישן |
| `skipped` | הבקשה נעצרה לפני אימות חי, למשל עקב תחביר שגוי |

האימות משווה את שם המסד, הגרסה הראשית ושני חלקי סכמת `pg_dump --schema-only`. הוא אינו בודק שורות, הרשאות או קוד פנימי של הרחבות. הסכמה עדיין יכולה להשתנות אחרי הבדיקה האחרונה.

**אכיפה דורשת מסלול כתיבה יחיד.** רק תהליך פריסה מהימן יכול לחייב את ההחלטה. סוכן עם הרשאות כתיבה ישירות יכול לעקוף את הבדיקה. הכלי אינו מבצע שינוי בייצור.

[יומן השינויים](../CHANGELOG.md) · [הנחיות בידוד](../SECURITY.md) · [מדריך הסוכן](AGENT_GATE.md)
