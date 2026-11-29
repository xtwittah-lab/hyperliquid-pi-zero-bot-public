# Optional units

These units are **not** copied or enabled by the install steps in the main README.

## `hyperliquid-pi-connect-setup.service`

**Optional.** Do not install it unless you want [Raspberry Pi Connect](https://www.raspberrypi.com/documentation/services/connect.html).

The service turns Connect on for user `pi` and, if you are not signed in, captures a verification URL. That URL is a remote sign-in path. It can be written under the bot directory and under `/boot/firmware/`, and it can be sent to `HL_WEBHOOK_URL`. Trading, the failsafe, the dashboard, and the TFT do not need this unit.

If you enable it:

- treat the sign-in URL as a secret
- do not commit `rpi_connect_url.txt` (it is gitignored)
- do not share screenshots that include the URL
