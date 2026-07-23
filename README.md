# MAV Deck

Dashboard web lokal untuk menampilkan attitude dan nilai motor dari MAVLink UDP, plus video WebRTC dari kamera RTSP. `server.py` menangani telemetri dan web dashboard. Video dapat diteruskan langsung oleh MediaMTX atau dinormalisasi lebih dulu oleh FFmpeg ketika codec kamera tidak kompatibel dengan WebRTC.

## Jalankan cepat

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./install_mediamtx.sh
python3 server.py \
  --rtsp-url 'rtsp://user:password@192.168.1.20:554/stream1' \
  --webrtc-additional-hosts 192.168.1.100
```

Buka [http://localhost:8080](http://localhost:8080). Dari perangkat lain di LAN, buka `http://IP_KOMPUTER:8080`.

`install_mediamtx.sh` mendeteksi OS dan arsitektur, mengunduh rilis MediaMTX terbaru dari [repository resminya](https://github.com/bluenviron/mediamtx/releases), memverifikasi SHA-256, lalu memasangnya sebagai `./mediamtx`. `server.py` akan mendeteksi binary tersebut secara otomatis.

Untuk memasang versi tertentu atau memperbarui binary yang sudah ada:

```bash
./install_mediamtx.sh --version v1.18.2
./install_mediamtx.sh --force
```

Port default yang perlu diizinkan:

- `8080/TCP` untuk dashboard.
- `14550/UDP` untuk MAVLink.
- `8889/TCP` untuk handshake WHEP.
- `8189/UDP` untuk media WebRTC.

FFmpeg hanya wajib untuk mode `transcode`. Pastikan build FFmpeg menyediakan encoder `libx264`:

```bash
ffmpeg -hide_banner -encoders | grep libx264
```

## Uji tanpa flight controller

```bash
python3 server.py --simulate
```

Mode ini menggerakkan attitude dan empat motor dengan data dummy sehingga UI bisa langsung diperiksa.

Tanpa `RTSP_URL`, MediaMTX tidak dijalankan dan panel video tetap offline.

## Video RTSP ke WebRTC

Tersedia dua aliran video.

Mode default `passthrough` tidak melakukan encode ulang:

```text
Kamera RTSP → MediaMTX → WebRTC/WHEP → elemen <video> di browser
```

Gunakan mode ini ketika H.264 tidak mengandung B-frame:

```bash
python3 server.py \
  --rtsp-url 'rtsp://user:password@192.168.1.20:554/stream1' \
  --video-mode passthrough
```

Mode `transcode` menghasilkan H.264 Baseline tanpa B-frame:

```text
Kamera RTSP → FFmpeg/libx264 → MediaMTX → WebRTC/WHEP → <video>
```

Aktifkan untuk H.264 dengan B-frame, H.265 yang tidak didukung browser, atau codec lain yang perlu dinormalisasi:

```bash
python3 server.py \
  --rtsp-url 'rtsp://user:password@192.168.1.20:554/stream1' \
  --video-mode transcode
```

Transcoding default menggunakan preset `ultrafast`, CRF 23, GOP 30, H.264 Baseline, dan selalu mematikan B-frame. Nilainya dapat disesuaikan:

```bash
python3 server.py \
  --rtsp-url 'rtsp://user:password@192.168.1.20:554/stream1' \
  --video-mode transcode \
  --transcode-preset veryfast \
  --transcode-crf 21 \
  --transcode-gop 30
```

Preset yang lebih cepat mengurangi latensi dan beban CPU, tetapi membutuhkan bitrate lebih besar. CRF yang lebih rendah menghasilkan kualitas lebih tinggi dan ukuran data lebih besar.

MediaMTX dan FFmpeg dijalankan sebagai child process oleh `server.py` serta dihentikan ketika dashboard berhenti. Dalam mode transcode, RTSP publisher MediaMTX hanya mendengarkan di `127.0.0.1:8554`. Jika port tersebut sudah digunakan, pilih port lain dengan `--mediamtx-rtsp-port`. URL RTSP lengkap tetap berada di backend; `/api/config` hanya mengekspos URL yang sudah dihapus username, password, dan query-nya.

Periksa codec kamera dengan:

```bash
ffprobe \
  -v error \
  -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,profile,level,has_b_frames,width,height,r_frame_rate \
  -of default=noprint_wrappers=1 \
  'rtsp://user:password@192.168.1.20:554/stream1'
```

Hasil paling kompatibel untuk passthrough WebRTC adalah H.264 tanpa B-frame:

```text
codec_name=h264
has_b_frames=0
```

H.265 dapat dicoba dengan mode passthrough, tetapi dukungan decoding WebRTC H.265 bergantung pada browser, sistem operasi, dan hardware. Gunakan `--video-mode transcode` jika stream tidak tampil atau MediaMTX melaporkan B-frame.

`WEBRTC_ADDITIONAL_HOSTS` sebaiknya berisi IP LAN server yang dapat dijangkau browser. Beberapa host dapat dipisahkan dengan koma. Jika MediaMTX berada di balik reverse proxy atau memakai hostname khusus, set URL lengkap melalui `WEBRTC_PUBLIC_URL`.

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
  --video-mode transcode \
  --ffmpeg-bin ffmpeg \
  --transcode-preset ultrafast \
  --transcode-crf 23 \
  --transcode-gop 30 \
  --mediamtx-bin ./mediamtx \
  --webrtc-path camera \
  --webrtc-port 8889 \
  --webrtc-udp-port 8189 \
  --webrtc-additional-hosts 192.168.1.100 \
  --motor-channels 1,2,3,4 \
  --host 0.0.0.0 \
  --port 8080
```

Semua opsi utama juga dapat diberikan lewat environment variable. Lihat `.env.example`.

## Menjalankan test

```bash
python3 -m unittest discover -s tests -v
```
