# Aurora Access Bot

Does the "Aurora Portal PM Access Request" RITM for you. For each PM it:

1. opens their Aurora profile in its own Edge tab (searches Manage Team Members by e-mail),
2. looks for the **Ultimate Billing Client** on the profile:
   - client missing: **Assign New Client** (Client, Role, Project, Project Permission Group, Workspace), then **Add Client**
   - client present: **Assign Project** inside that client, then **Add Project**
   - workspace already there: changes nothing and records "already had access"
3. takes the screenshots (profile, filled form, result with the alpha code highlighted) and
   stacks them into **one picture per user**, with a **Copy** button for each, ready for the work notes.

**All it needs is Python.** No .bat, no .exe, no pip, no admin rights.
It drives the Edge that is already installed, through Edge's own built-in remote control (it only talks to `127.0.0.1`, your own laptop).
Nothing in ServiceNow is changed.

---

## 1. One-time setup on the work laptop

1. Copy this folder to the laptop, e.g. `Documents\aurora_access_tool`. It only needs `aurora_access.py` and `ticket.txt`.
2. Install **Python** from **Company Portal** (search "Python"; any version 3.8 or newer is fine).
   - Not in Company Portal? Try "Python 3.12" from the **Microsoft Store**: it installs for your user only, no admin.
   - Neither? Ask IT to publish Python in Company Portal.
3. That's all. There is nothing else to install.

## 2. Starting it

Use whichever of these works on the laptop:

- **Double-click `aurora_access.py`.** A window with a menu opens.
- **If double-clicking opens the file in Notepad or an editor instead:** open **IDLE** from the Start menu (it comes with Python),
  then *File → Open → aurora_access.py*, then press **F5**. The menu appears in the IDLE window.
- **VS Code** (if you have it from Company Portal): open `aurora_access.py` and press the ▶ *Run Python File* button.

The menu:

```
   1   Run the ticket        (fills the forms, asks you before each save)
   2   Dry run               (fills the forms, never saves - for testing)
   3   Open profile tabs only
   4   Open the latest report (Copy buttons for the RITM work notes)
   5   Edit ticket.txt
   6   Open the runs folder
   Q   Quit
```

## 3. Every ticket

1. Press **5**: `ticket.txt` opens in Notepad. Fill it from the RITM, then save it:

   | ticket.txt  | RITM field                               |
   |-------------|------------------------------------------|
   | `TICKET`    | Number (RITM…)                           |
   | `CLIENT`    | Ultimate Billing Client                  |
   | `PROJECT`   | Engagement                               |
   | `WORKSPACE` | Alpha Code                               |
   | `USERS:`    | paste the Project Managers rows below it |

   When pasting users, only the e-mail addresses are used. Whole rows, extra columns and blank lines are fine.
   The menu header shows what it read (ticket, client, alpha code, number of users), so you can check it.
2. Press **1**. A separate Edge window opens. It is not your normal Edge window.
   - **First time only:** sign in to Aurora in that window. The login is remembered after that.
3. For each user the bot fills the form, then shows a **yellow box** at the bottom-left of the page.
   Check the form, then press **Save** or **Skip**.
   To skip the yellow box completely, set `CONFIRM_BEFORE_SAVE = no` in ticket.txt.
4. When everything is done, a **report tab** opens. For each user:
   - press **Copy screenshots of user N**,
   - click into the RITM work note and press **Ctrl+V**.

   **Copy text** at the top copies the summary text.
   If a Copy button ever fails, right-click the picture and choose *Copy image*.
   Menu **4** opens the latest report again later.

While it runs you can use other windows. The bot's Edge window can stay behind them, but don't close its tabs while it is working.
When it's finished, all the user tabs stay open so you can review them.

### First time on the real Aurora: test without saving

- Menu **2 (Dry run)** does everything but then clicks **Don't Save**, so nothing is changed.
- A good safe test is a ticket you have **already finished**. Every user should come back as *"already had access"*.

## 4. When it gets stuck

If a screen looks different from what it expects, the bot **stops on that user** and shows the yellow box:

- **I finished it by hand – continue**: do that user yourself in the tab. The bot then checks the result, takes the screenshot and moves on.
- **Retry automation**: tries that user again.
- **Skip this user**: moves on without changing anything.

It never saves a half-filled form. If the save button is greyed out, or the workspace doesn't show up afterwards, it stops and tells you.

These cases always come back to you:

- **NOT FOUND**: the e-mail isn't in Aurora.
- **INACTIVE / INVITED**: the user's Aurora status isn't Active. The bot still processes them but flags it.
- **The project is on the user but not that workspace**: add the workspace by hand with the pencil icon on the project.

## 5. Output

Each run gets its own folder in `runs\`, named like `RITM0295324_2026-12-19_031500\`:

- `report.html`: the page with the Copy buttons
- `01_Rahul.Anil_ALL.png`: the combined picture for that user
- `01_Rahul.Anil_1_profile.png`, `_2_form.png`, `_3_result.png`: the separate screenshots
- `worknote.txt`, `results.csv`, `run.log`

## 6. Troubleshooting

- **The window flashes and closes when double-clicked**: start it from IDLE (F5) instead, to see the message.
- **"Edge started but did not accept the remote-control connection"**:
  - Close any Edge window left over from an earlier run of the bot and try again.
  - If it still happens, your company has probably switched Edge's remote control off. Then a version that runs inside the browser is needed.
- **"Couldn't find Microsoft Edge"**: put the full path of `msedge.exe` after `BROWSER =` in ticket.txt.
- **Sign-in loops / "device not compliant"**: in the bot's Edge window, sign in to the Edge profile with your work account, then run again.
- The **`browser-profile` folder holds your Aurora login**. Don't copy or share it.
- `run.log` and the `_error.png` screenshot in the run folder show where it stopped.
