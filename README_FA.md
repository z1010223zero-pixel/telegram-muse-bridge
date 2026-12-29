<div dir="rtl">

# پل تلگرام و وی‌چت برای Muse

[English](README.md) · [简体中文](README_ZH.md) · **فارسی**

> دستیار هوش مصنوعی Meta Muse را از تلگرام و وی‌چت کنترل کنید. بدون پورت عمومی و بدون Webhook. هزینهٔ VM در زمان بیکاری هم صفر است، و اگر بخواهید می‌تواند همیشه آنلاین بماند.

این پروژه یک دروازهٔ (gateway) خودمیزبان است که ربات تلگرام و وی‌چت شما را به Muse وصل می‌کند. پیام‌ها فقط از کاربرانی پذیرفته می‌شوند که در allowlist هستند. Muse فقط وقتی پیام برسد بیدار می‌شود و در زمان بیکاری خودکار می‌خوابد. با حالت «همیشه آنلاین» (`keep_awake`) هم اتصال گرم می‌ماند و پاسخ بدون انتظار شروع می‌شود.

---

## دو حالت استقرار

| | **حالت ۱: داخل VM خود Muse** | **حالت ۲: سرور/VPS شبانه‌روزی (پیشنهادی)** |
| :--- | :--- | :--- |
| سرور اضافه | لازم نیست | یک VPS لینوکسی یا سرور خانگی |
| کانال‌ها | تلگرام | تلگرام + وی‌چت |
| چند حساب | هر VM یک حساب | یک gateway برای همهٔ حساب‌ها |
| همیشه آنلاین | محدود به خواب VM | ✅ با `keep_awake` |

---

## نصب سریع (حالت ۲، پیشنهادی)

۱. مخزن را در `/opt/telegram-muse-bridge` کلون کنید، حساب Muse را با [muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) جفت (pair) کنید و راه‌اندازی خودکار آن را خاموش کنید تا مدیریت خواب/بیداری با gateway باشد:

</div>

```bash
sudo systemctl disable --now musegadget@<account>.service
```

<div dir="rtl">

۲. جادوگر نصب را اجرا کنید (به `pip` نیازی نیست، فقط Python 3.10 به بالا):

</div>

```bash
sudo python3 /opt/telegram-muse-bridge/scripts/setup.py
```

<div dir="rtl">

۳. سرویس را روشن کنید:

اگر حالت همیشه آنلاین را از همان ابتدا می‌خواهید، `--keep-awake` را به دستور بالا اضافه کنید.

</div>

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now tg-muse-gateway.service
```

<div dir="rtl">

برای به‌روزرسانی‌های بعدی، `scripts/deploy.sh` را اجرا کنید. راهنمای کامل در [`gadget-gateway/DEPLOY.md`](gadget-gateway/DEPLOY.md) است.

### با Docker

</div>

```bash
mkdir -p config data
cp gadget-gateway/config.template.json config/tg-gateway.json
docker compose up -d tg-gateway
```

<div dir="rtl">

### حالت ۱ (بدون سرور، داخل خود Muse)

این جمله را مستقیم برای Muse بفرستید:

</div>

```text
Help me connect Telegram using https://github.com/z1010223zero-pixel/telegram-muse-bridge — follow AGENTS.md.
```

<div dir="rtl">

---

## ⚡ حالت همیشه آنلاین (`keep_awake`)

به‌طور پیش‌فرض، اتصال به Muse بعد از `idle_timeout_sec` ثانیه بیکاری قطع می‌شود و پیام بعدی باید صبر کند تا دوباره وصل شود. با `keep_awake`:

- اتصال Muse از همان لحظهٔ شروع gateway گرم نگه داشته می‌شود و هیچ‌وقت خودکار نمی‌خوابد.
- اگر اتصال قطع شود، در دورهٔ بعدی watchdog (پیش‌فرض ۱۵ ثانیه) دوباره برقرار می‌شود.
- اتصال‌های HTTP به تلگرام باز نگه داشته و دوباره استفاده می‌شوند (keep-alive). هر پیام و هر ویرایش هنگام پخش زندهٔ پاسخ، دیگر لازم نیست اتصال TLS جدید بسازد و پاسخ‌ها سریع‌تر می‌رسند. تنظیمات پراکسی (`HTTPS_PROXY`) همچنان رعایت می‌شود.
- یک lease بین‌پردازه‌ای در دیتابیس مشترک ثبت می‌شود، پس پل وی‌چت هم اتصال را نمی‌خواباند.
- اگر بیدار کردن شکست بخورد (مثلاً VM معلق است و باید لاگین کنید)، تلاش‌ها با فاصلهٔ فزاینده تکرار می‌شوند (۳۰ ثانیه تا ۱۰ دقیقه) و سرور را بمباران نمی‌کنند.

فعال‌سازی دائمی در `config.json` (برای همهٔ حساب‌ها در `defaults`، یا فقط برای یک حساب):

</div>

```json
{
  "defaults": { "keep_awake": true },
  "accounts": [
    { "name": "account1", "keep_awake": true }
  ]
}
```

<div dir="rtl">

یا روشن/خاموش کردن موقت از خود تلگرام (فقط برای کاربران allowlist): `/keepawake on`، `/keepawake off` و `/keepawake default` (برگشت به مقدار فایل کانفیگ). تغییرِ با دستور تا ری‌استارت gateway می‌ماند.

> نکته: خود Meta ممکن است VM ابری را در سمت خودش معلق کند. در آن صورت gateway از مسیر Web Wake (اگر تنظیم شده باشد) آن را بیدار می‌کند.

---

## دستورات ربات

| دستور | توضیح |
| :--- | :--- |
| `/status` | وضعیت بیداری/خواب، جلسهٔ فعال و شمارش معکوس خواب |
| `/ping` | تست سرعت: تأخیر تلگرام و اتصال Muse، حالت و مدت روشن بودن (Muse را بیدار نمی‌کند) |
| `/keepawake [daemon\|on\|off\|default]` | حالت همیشه آنلاین (`daemon` پیشنهادی: فقط سرویس `musegadget` را فعال نگه می‌دارد، بدون Web Wake/Chromium پس‌زمینه) |
| `/sleep` | قطع فوری اتصال Muse (در حالت همیشه آنلاین مجاز نیست) |
| `/cancel` یا `/stop` | لغو پیگیری پاسخ در حال اجرا |
| `/new` | ساخت یک گفتگوی جانبی جدا |
| `/main` | برگشت به گفتگوی اصلی Muse |
| `/sessions`، `/use <n>`، `/rename <n> <نام>` | فهرست، جابه‌جایی و نام‌گذاری گفتگوهای جانبی |
| `/approvals` | مشاهده و پاسخ به درخواست‌های تأیید Muse *(اختیاری)* |
| `/screen` | اسکرین‌شات از مرورگر ابری Muse *(اختیاری)* |
| `/watch [ثانیه]` | پیش‌نمایش زندهٔ مرورگر ابری *(اختیاری)* |

قابلیت‌های اختیاری (`enable_native_approvals`، `enable_browser_screenshots`، `enable_live_browser_preview`، `stt` و…) به‌طور پیش‌فرض خاموش‌اند و از `config.json` روشن می‌شوند. توضیح کامل هر کدام در [`gadget-gateway/DEPLOY.md`](gadget-gateway/DEPLOY.md) است.

---

## امنیت

- توکن ربات، کوکی‌ها و اعتبارنامه‌ها هرگز لاگ یا چاپ نمی‌شوند. فایل‌های کانفیگ باید دسترسی `0600` داشته باشند.
- فقط کاربران موجود در `allowed_user_ids` می‌توانند با ربات کار کنند. هر کس به ربات دسترسی داشته باشد، عملاً به Muse شما دسترسی دارد. پس این فهرست را خالی یا باز نگذارید.
- تأیید پرداخت‌ها از دکمه‌های تلگرام ممکن نیست و باید در اپ رسمی Muse انجام شود.

---

## عیب‌یابی

</div>

```bash
python3 gadget-gateway/muse_doctor.py preflight --tg-config /etc/tg-muse-gateway/config.json
python3 gadget-gateway/muse_doctor.py health    --tg-config /etc/tg-muse-gateway/config.json
```

<div dir="rtl">

کدهای خروج: `0` یعنی سالم، `1` هشدار و `2` بحرانی.

<div dir="rtl">

> برای جدول کامل قابلیت‌ها، تنظیمات پیشرفته و مستندات عملیات، به نسخهٔ [انگلیسی (`README.md`)](README.md) یا [چینی ساده‌شده (`README_ZH.md`)](README_ZH.md) مراجعه کنید.

</div>

</div>
