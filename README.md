# Efficient Parking

## Information about our project

The [**Efficient Parking**](https://efficient-parking.github.io) project was born from the idea of simplifying car parking operations. Our business model proposes not to use tickets for payment, eliminating any risk of loss and reducing the environmental impact. Furthermore, our product aims to speed up payments by avoiding unnecessary long queues. The simple and minimal interface allows even the less knowledgeable of technology to use our service. The progressive abandonment of cash will be favored by our new system based on digital payments, without the need for a physical credit card.

For new visitors from other cities it will be impossible to lose the car thanks to the integration of Google Maps both on the site and on the application, which allows you to get directions to return to the parking lot.

The web backend stores salted password hashes and parking records in SQLite on the Raspberry Pi.

---

## Technical specifications

The `ep.py` script contains the camera processing, SQLite storage and web API. Its `camera` and `serve` commands run as separate processes and use the same local database. The camera recognizes license plates with OpenCV and Tesseract while the API serves the signed-in user's parking details.

---

## Contributors

We are two IT students from Vicenza, Italy:

| | | | | | |
|:---|:---|:---|:---:|:---|:---|
| [<img src="https://github.com/lorenzozoccarato.png" width="40">](https://github.com/lorenzozoccarato) | Lorenzo Zoccarato | [@lorenzozoccarato](https://github.com/lorenzozoccarato) | Student |ITIS Rossi| 5AIT|
| [<img src="https://github.com/roberto-costa.png" width="40">](https://github.com/roberto-costa) | Roberto Costa | [@roberto-costa](https://github.com/roberto-costa) | Student |ITIS Rossi| 5AIT|

---

## Releases

You can can download materials by visiting the [Release Page](../../releases).

---

# Raspberry Pi setup

Use Raspberry Pi OS with Picamera2 support. From this repository's directory, install the camera and API dependencies.

```sh
sudo apt update
sudo apt install --no-install-recommends python3-picamera2 python3-opencv python3-venv python3-waitress tesseract-ocr tesseract-ocr-eng
python3 -m venv --system-site-packages ~/.local/share/efficient-parking/venv
. ~/.local/share/efficient-parking/venv/bin/activate
python -m pip install pytesseract
```

Run the commands as the same user. The database is created at `~/.local/share/efficient-parking/parking.sqlite3`. Set `EP_DATABASE` or pass `--db /path/to/parking.sqlite3` before the subcommand to select a different local file. Keep the database outside the website repository.

Before users register, associate each plate with an email address from the parking operator's verified customer records. Users can then request their code directly on the website by entering that plate and email address. The API sends the code to the address stored on the Pi. Users finish registration with the code and a password of 12 to 128 characters. The code works once, expires after 24 hours and is replaced when a new one is issued. Requests for the same plate can send at most one code every two minutes.

```sh
python ep.py authorize-plate AB123CD driver@example.com
```

Use `python ep.py set-password AB123CD` to reset an existing account's password and revoke its sessions.

Start the camera and API in separate terminals, activating the virtual environment in each.

In the API terminal, configure the SMTP settings provided by your mail provider. Port 587 uses STARTTLS. Port 465 uses implicit TLS. Replace the example settings with your provider's values and enter the SMTP password when prompted.

```bash
export EP_SMTP_HOST=smtp.example.com
export EP_SMTP_PORT=587
export EP_SMTP_FROM=parking@example.com
export EP_SMTP_USERNAME=parking@example.com
read -rs -p "SMTP password: " EP_SMTP_PASSWORD
export EP_SMTP_PASSWORD
printf '\n'
```

Keep SMTP credentials on the Pi. Without `EP_SMTP_HOST`, login and parking remain available and the email request endpoint returns service unavailable.

```sh
python ep.py camera
python ep.py serve
```

The camera accepts Italian plates in the `AA123AA` format. At a single shared gate, each confirmed passage alternates between entry and exit for that plate. The script suppresses repeat readings during continuous detection and shortly after a plate disappears. A missed passage can leave the next one classified incorrectly.

The API listens on `127.0.0.1:8080`. Use a tunnel or HTTPS reverse proxy to provide a public address for the API, forwarding to that local port. Set `EP_API_BASE_URL` in the website's `assets/js/api.js` to the public HTTPS address. If you publish the site to a different hostname, start the API with `serve --origin https://your-site.example`. The API authorizes parking data using expiring sessions and only returns the current or most recent stay for the signed-in account.

---

# Mechanical drawings

This repository contain CAD files of Raspberry Pi cover for Pi Camera. Follow this [site](https://tinkererblog.wordpress.com/2015/07/28/how-i-designed-a-compact-weatherproof-raspberry-pi-case/) for more instructions.

You can download the CAD releases by visiting the [Release Page](../../releases).

