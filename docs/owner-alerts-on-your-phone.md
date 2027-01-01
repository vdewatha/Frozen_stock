# Get alerts on your phone

The app can send its alerts to Telegram, to a mailbox, or to a web address. Telegram is the easiest. It takes about five minutes, and one publish.

Do this outside 09:25-16:05 New York time on market days, because publishing is refused then.

## Telegram

1. Install Telegram on your phone. In its search, open **@BotFather**, press Start, and send `/newbot`. Give the bot a name. BotFather answers with a **token**, a long text with a colon in it. Treat it like a password.
2. BotFather also gives a link to your new bot. Open it and press **Start**. Without this the bot may not write to you.
3. Search for **@userinfobot** and press Start. It answers with your **Id**, a number.
4. In Replit, open **Secrets** and add:

   | Name | Value |
   |---|---|
   | `ALERT_TELEGRAM_BOT_TOKEN` | the token |
   | `ALERT_TELEGRAM_CHAT_ID` | the number |
   | `ALERT_MIN_SEVERITY` | `critical` |

5. **Publish.** The running app only sees new secrets after a publish.
6. In the app, open **Activity, Notifications**, go to the bottom, and press **Send a test message**. Your phone should buzz within seconds. If not, the screen says what is wrong.

With `critical` you get a message when trading stops or a stock has no stop, and one summary a day at 17:00. In a quiet week that is the summary and a few more. With `warning` you get more.

## Email instead

Gmail does not accept your normal password here. Make an **app password** in your Google account first (Security, 2-Step Verification, App passwords).

| Name | Value for Gmail |
|---|---|
| `ALERT_EMAIL_SMTP_HOST` | `smtp.gmail.com` |
| `ALERT_EMAIL_SMTP_USERNAME` | your address |
| `ALERT_EMAIL_SMTP_PASSWORD` | the app password |
| `ALERT_EMAIL_FROM` | your address |
| `ALERT_EMAIL_TO` | where the alerts go; more than one with a comma between them |

Then steps 5 and 6.

## Good to know

- To stop the messages, delete the secrets and publish.
- If a service is away, a critical alert is tried again every 30 minutes for as long as it is open.
- If the whole app is down, it cannot send anything. The watch on GitHub opens an issue for that; GitHub normally mails you about it.
