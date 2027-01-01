# The buttons, a normal Monday, and what to press when something is wrong

Paper account only. Times are New York. Each row was played for a simulated week (31 December 2026).

## What each button does

| Button (where) | New buys | Sales that fall due | Stop-losses | How it ends |
|---|---|---|---|---|
| **Kill Switch** (Risk & Safety) | stop | go on | stay, missing ones are put back | Reset (admin) |
| **Pause Strategies** (Risk & Safety) | stop | go on | stay, missing ones are put back | Resume beside it (admin) |
| **Halt account** (Portfolio, Ledger) | stop | **wait** | stay, missing ones are put back | Resume paper recovery (admin) |
| **Cancel orders** (Recovery) | stop | **wait** | **all removed, none put back** | Resume paper recovery (admin) |
| **Cancel and flatten** (Recovery) | stop | everything is sold now | none needed once all is sold | Resume paper recovery (admin) |

- To stop buying, use **Kill Switch**. It is the mildest.
- A buy sent before the press can still fill. Only the two cancel buttons cancel it at once.
- If a cancel button reports something unfinished, press it again until it reports nothing left.
- **Three buttons say Resume.** The one beside Pause Strategies only ends that pause. "Resume paper recovery" ends a halt or cancel, and turns the kill switch off too; so does "Resume" on the ledger (Portfolio, Ledger), shown while halted. It can refuse for 15 minutes after a pause, or while an order is being filled, and it says why.
- **Alerts** (Activity, Notifications): most open critical alerts block buying. Acknowledge does not lift that. **Resolve** does.

## A normal Monday

| Time | Normal |
|---|---|
| 08:00 | Missing stops go back. After a weekend off, the bot may have paused itself. |
| by 08:30 | It has resumed by itself. |
| 09:30 | Sales that are due go out. |
| from 09:45 | First buys. A day without any is normal. |
| 10:00 | Not halted, no critical alert open, every stock has a stop. VOO and SGOV never have one. |
| 16:15 | Not halted, cash and shares match. |

Do not publish between 09:25 and 16:05.

## Five signs that something is wrong

| You see | Press |
|---|---|
| Buys you do not understand, or the same order twice | Kill Switch |
| A stock without a stop for over 15 minutes while Alpaca answers | Close on that stock (Portfolio, Ledger) |
| Halted for over 40 minutes, and Alpaca is working | Resume paper recovery, and read its answer |
| Not halted, but no buys, and a critical alert is open | Read the alert, then Resolve |
| You want out of everything | Cancel and flatten, until it reports nothing left |

## If you sell at Alpaca's own website

The bot does not take a sale by hand as "stay out". Played with a simulated broker, app running or off:

| You did at Alpaca | The bot |
|---|---|
| Sold one stock | books it, goes on, and may buy the same stock again after 30 minutes |
| Sold part of a stock | puts a stop on the shares that are left |
| Cancelled stops | puts them back within minutes |
| Sold everything, VOO and SGOV too | pauses itself when over half of the account changed hands in 24 hours. **The next day it resumes by itself and buys again**, VOO and SGOV at once |

- To stay out, use **Cancel and flatten** here, or press **Kill Switch** before or after selling at Alpaca. Press it also when it is already on: only your own press holds.
- To start again, press Resume paper recovery. It refuses while over a quarter of the account changed hands in the last 24 hours ("risk.turnover").

## Where the screens say less than they should

- Halt account does not say that due sales wait until you resume.
- Acknowledge does not say that buying stays blocked.
- The Resume beside Pause Strategies does not say that it leaves a halt in place.
