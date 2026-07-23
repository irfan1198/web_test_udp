# MAV Deck

Dashboard web lokal untuk menampilkan attitude dan nilai motor dari MAVLink UDP, plus video dari kamera RTSP. Backend hanya membutuhkan Python, `pymavlink`, dan FFmpeg. Tidak ada CDN atau framework frontend yang dibutuhkan saat dashboard berjalan.

## Jalankan cepat

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 server.py --rtsp-url 'rtsp://user:password@192.168.1.20:554/stream1'
```

Buka [http://localhost:8080](http://localhost:8080). Dari perangkat lain di LAN, buka `http://IP_KOMPUTER:8080` dan pastikan firewall mengizinkan TCP 8080 serta UDP 14550.

> FFmpeg harus tersedia di PATH. Di Ubuntu/Debian: `sudo apt install ffmpeg`.

## Uji tanpa flight controller

```bash
python3 server.py --simulate
```

Mode ini menggerakkan attitude dan empat motor dengan data dummy sehingga UI bisa langsung diperiksa.

## Sumber MAVLink

Default listener adalah:

```text
udpin:0.0.0.0:14550
```

Atur autopilot, router MAVLink, atau ground station untuk mengirim UDP ke `IP_KOMPUTER:14550`. Dashboard membaca:

- `ATTITUDE` untuk roll, pitch, yaw, dan angular rate.
- `SERVO_OUTPUT_RAW` untuk PWM motor.
- `ACTUATOR_OUTPUT_STATUS` sebagai fallback output ternormalisasi.

Jika motor tidak berada di channel 1–4, tentukan pemetaannya:

```bash
python3 server.py --motor-channels 5,6,7,8
```

## Opsi umum

```bash
python3 server.py \
  --mavlink udpin:0.0.0.0:14550 \
  --rtsp-url 'rtsp://user:password@camera.local:554/stream1' \
  --rtsp-transport tcp \
  --motor-channels 1,2,3,4 \
  --host 0.0.0.0 \
  --port 8080
```

Semua opsi utama juga dapat diberikan lewat environment variable. Lihat `.env.example`. URL RTSP diproses hanya di backend; username dan password tidak dikirim ke browser. FFmpeg mengubah RTSP menjadi stream MJPEG lokal agar dapat ditampilkan browser tanpa plugin.

## Menjalankan test

```bash
python3 -m unittest discover -s tests -v
```
