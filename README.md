# Audi AWTRIX Battery and Location Monitor

Display your Audi EV battery status on an AWTRIX 3 display (Ulanzi TC001) with location awareness.

![Example Display](awtrix.png)

## Features

- **Battery display**: Percentage, color-coded levels (green/orange/red), progress bar.
- **Location awareness**: Shows different icons and info when at home, driving, or parked away.
- **Reverse geocoding**: Displays street and town when parked away from home.
- **Multi-vehicle support**: Track multiple Audis with custom names.

## Requirements

- Ulanzi TC001 with AWTRIX 3 firmware.
- Audi EV with active Audi Connect.
- Python 3.7+ with `aiohttp` and `requests` packages.

## Installation

1. Install dependencies:

   ```bash
   sudo apt install python3-aiohttp python3-requests  # Ubuntu/Debian
   # or: pip install aiohttp requests
   ```

2. Download required AWTRIX icons (via AWTRIX web UI → Icons):
   - **Battery levels**: 6354, 6355, 6356, 6357, 6358
   - **Charging**: 21585
   - **Driving**: 1172
   - **Parked**: 70271
   - **Error**: 33180
   - **Unknown status**: 62293

3. (Optional) Disable default AWTRIX apps:
   ```bash
   curl -X POST http://192.168.1.x/api/settings -H 'Content-Type: application/json' \
     -d '{"TIM": false, "DAT": false, "HUM": false, "TEMP": false, "BAT": false}'
   ```

## Configuration

Create `config.json`:

```json
{
  "username": "your.email@example.com",
  "password": "your_password",
  "awtrix_ip": "192.168.1.x",
  "home": {
    "lat": 53.896171,
    "lon": -0.962557
  },
  "vehicles": {
    "WAUXXXXXXXXXXXXXX": "Q4",
    "WAUXXXXXXXXXXXXXX": "Q6",
    "WAUXXXXXXXXXXXXXX": "Q8",
    "WAUXXXXXXXXXXXXXX": "GT"
  }
}
```

- `home`: Your home coordinates (enables location features). Get from Google Maps or similar.
- `vehicles`: Map of VIN → display name. To list the VINs on your account, fill in `username` and `password` and run `python3 audi_connect.py -c config.json`.

## Signing in to Audi

The first run signs in to myAudi with the e-mail and password from `config.json`. Later runs reuse the cached tokens and do not send the password again.

- **Marketing prompts**: If Audi shows its "consent to personalised communications" prompt during sign-in, the script answers "Not now". It never opts in.
- **Blocked sign-in**: If Audi puts a captcha or a new terms page in front of the login, sign in once in a browser instead:

  ```bash
  python3 audi_connect.py --browser-login
  ```

  Open the printed link, sign in, then paste the address of the `localhost:8080` page the browser fails to load.
- **Failed sign-in**: After a rejected or blocked password sign-in, the script waits 6 hours before trying the password again, so a cron job cannot get the account locked. To retry sooner, fix the cause and delete `~/.audi_tokens.json`.

[AUTH_STATUS.md](AUTH_STATUS.md) records how the login works and what to check if it breaks.

## Usage

Run manually:

```bash
python3 audi_awtrix.py -c config.json
```

Run with geocode caching (recommended):

```bash
python3 audi_awtrix.py -c config.json -g geocode.sqlite3
```

Automate with cron (every 15 minutes between 08:00–23:45):

```cron
*/15 8-23 * * * /usr/bin/python3 /path/to/audi_awtrix.py -c /path/to/config.json -g /path/to/geocode.sqlite3 >> /path/to/audi_awtrix.log 2>&1
```

## Display Behavior

Messages have a 15-minute lifetime and disappear from the display if not refreshed by the next cron run.

### At Home

- Shows: `Q4 75%`.
- Icon: Battery level icon (charging icon if charging, error icon if error state).
- Duration: 8 seconds.

### Driving

- Shows: `Q4 - 75% - 1430` (current time).
- Icon: Car icon (charging icon if charging, error icon if error state).
- Duration: 8 seconds.

### Parking Status Unknown

- Shows: `Q4 75%` (same as at home).
- Icon: Unknown status icon (62293).
- Duration: 8 seconds.
- Triggered when the API returns 404 for the parking position endpoint.

### Connection Error

- Shows: `Q4 - CONNECTION ERROR`.
- Icon: Error icon.
- Duration: 8 seconds.
- Triggered when a vehicle's data cannot be read. If the sign-in itself fails, nothing is pushed and the existing messages expire after 15 minutes.

### Parked Away

- Shows: `Q4 - 75% - High Street, Cambridge - 1430` (parked today).
- Shows: `Q4 - 75% - High Street, Cambridge - yesterday` (if parked yesterday).
- Shows: `Q4 - 75% - High Street, Cambridge - 3 days ago` (if older).
- Icon: Parking icon (charging icon if charging, error icon if error state).
- Duration: 16 seconds.

## Configuration Constants

Edit the constants at the top of `audi_awtrix.py` to customize:

- `DURATION_HOME` / `DURATION_DRIVING` / `DURATION_PARKED`: Display durations.
- `HOME_DISTANCE_THRESHOLD`: Distance in meters to consider "at home" (default: 25m).
- `COLOR_HIGH_SOC` / `COLOR_MID_SOC` / `COLOR_LOW_SOC`: Status colors.
- `SOC_DISPLAY_MAX`: SoC percentage to show as "full" on progress bar (default: 80%).

## Troubleshooting

**Authentication fails**: Verify credentials and active Audi Connect subscription, then see [Signing in to Audi](#signing-in-to-audi). The log names the page the sign-in stopped at.

**Display not updating**: Check AWTRIX IP, network connectivity, and downloaded icons.

**Script errors**: Check the log file your cron entry writes to and verify VINs in config.

## Caching

- **Authentication tokens**: Auto-cached in `~/.audi_tokens.json`. The access token lasts an hour and is renewed with the cached refresh token, without a new login.
- **Reverse geocoding**: Optional SQLite LRU cache (max 10k entries) for location lookups. Enable with `-g` / `--geocode-cache` option to reduce API calls to OpenStreetMap Nominatim. Coordinates are rounded to ~11m precision for cache hits. Least recently used entries are automatically evicted when the cache is full.

## Security

- Keep config file secure (contains credentials): `chmod 600 config.json`.
- Tokens are auto-cached in `~/.audi_tokens.json` with restricted permissions.

## Credits

Built with Claude. Audi Connect API client adapted from [audi_connect_ha](https://github.com/audiconnect/audi_connect_ha). The browserless sign-in comes from [VW Group Connect](https://github.com/its-me-prash/vwgroup-connect-ha) by Prash Balan, by way of audi_connect_ha.

## License

MIT.
