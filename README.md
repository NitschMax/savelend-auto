# savelend-auto

Withdraws the full balance of the SaveLend subaccount "Primär" to the connected bank account once a month. Runs locally on macOS via launchd.

How a run works
1. Opens SaveLend in a Playwright Chromium window with its own profile (`.browser_profile/`). If the session from last time is still valid, the login is skipped.
2. Otherwise logs in with the email from `config.json` and the password from the macOS Keychain.
3. Reads the 6-digit PIN from the newest "Here is your pincode!" mail from info@savelend.se in Gmail (read-only Gmail API). SaveLend PIN mails must reach that Gmail account (forward them if the login address is elsewhere).
4. On the Uttag page it picks "Primär", reads its balance from the dropdown, enters it as the amount, picks the bank account, clicks "Gå vidare" and then "Bekräfta uttag".
5. Shows a macOS notification with the result and logs to `logs/savelend.log`. On a page timeout it saves a screenshot in `logs/`.

Safety switches in `config.json`
- `max_amount` stops the run if the balance is higher than expected.
- `min_amount` skips the withdrawal if there is (almost) nothing to withdraw.
- `bank_account_hint` (for example the last 4 digits) is required if SaveLend ever lists more than one bank account.
- The script also checks that the amount SaveLend carries in the confirmation URL matches the balance it read.
- `--dry-run` does everything except the final "Bekräfta uttag" click.

## Setup

```bash
cd savelend_auto
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

# Google OAuth client file downloaded from Google Cloud 
mv ~/Downloads/client_secret_*.json credentials.json

# Personal config (gitignored)
cp config.example.json config.json   # then set "email" to the SaveLend login address

# SaveLend password into the Keychain (prompts for it, nothing is echoed)
python -m keyring set savelend <your-savelend-login-email>

# One-time Gmail authorization (opens a browser window)
python savelend_withdraw.py --auth-only

# Test run that stops before confirming
python savelend_withdraw.py --dry-run --headed

# Monthly schedule (2nd of each month, 10:00)
./install_launchd.sh
```

The first time launchd runs the script, macOS may ask whether Python may read the "savelend" Keychain item. Choose "Always Allow".

## Google OAuth note

Publish the Google Cloud OAuth app (Audience, "Publish app") so the Gmail token does not expire after 7 days, then delete `token.json` and run `--auth-only` again. Google shows an "unverified app" warning once, which is expected for a personal app. The GitHub Pages site in `docs/` serves the homepage and privacy policy URLs Google asks for.

## Useful commands

```bash
tail -n 50 logs/savelend.log                          # last runs
launchctl kickstart gui/$(id -u)/se.savelend.withdraw  # run the scheduled job now
./install_launchd.sh remove                           # uninstall the schedule
```
