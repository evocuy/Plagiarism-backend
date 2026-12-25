# Penyimpanan PDF di MinIO

FastAPI memvalidasi upload sebelum menyimpan PDF ke bucket privat. API yang
sudah ada melayani PDF highlight dan pembanding ber-watermark setelah mengecek
izin akun. PostgreSQL menyimpan referensi file, metadata, dan hasil pengecekan.

Gunakan bucket yang sudah dibuat dan kredensial layanan untuk prefix
`plagiarism/`. Pastikan API dan worker dapat mencapai alamat internal MinIO.
Layanan perlu membaca, menulis, dan memeriksa objek di prefix tersebut, serta
menghapus objek jika transaksi upload gagal. Client SDK juga mencari lokasi
bucket. Cek aturan expiry bucket jika penyimpanannya dipakai bersama.

Enam variabel di bawah ini dibaca oleh API dan worker. Isikan nilai asli di
`.env` yang privat. Untuk endpoint HTTPS, gunakan `MINIO_USE_SSL=true`.

```dotenv
MINIO_ENABLED=true
MINIO_ENDPOINT=minio.internal:9000
MINIO_USE_SSL=false
MINIO_ACCESS_KEY=
MINIO_SECRET_KEY=
MINIO_BUCKET=
```

`MINIO_ENABLED` memilih tujuan file baru. Referensi file lama dan MinIO dapat
dibaca selama transisi. Frontend mengakses PDF melalui FastAPI.

Jika PUT atau verifikasi ke MinIO gagal, API menyimpan PDF unggahan mahasiswa
yang sudah valid di `uploads/student-uploads/` agar pekerjaan dapat masuk
antrean. Worker menyimpan PDF highlight yang sudah dirender di
`uploads/highlighted/` jika penyimpanan MinIO gagal. PDF pembanding yang sudah
diberi watermark juga dapat dilayani dari cache privat `uploads/watermarked/`
saat PUT atau verifikasi MinIO gagal. API dan worker memakai volume `uploads`
yang sama. Salinan ini bisa dimigrasikan setelah koneksi MinIO pulih.

## Aktifkan versi backend yang mendukung MinIO

Setelah commit tersedia di GitHub, jalankan dari folder backend di VM. Tunggu
pengecekan yang sedang berjalan selesai sebelum hentikan worker.

```bash
git pull --ff-only origin main &&
sudo docker compose -p backend build backend check-worker &&
sudo docker compose -p backend stop check-worker &&
sudo docker compose -p backend up -d --no-deps --no-build --wait --wait-timeout 120 backend &&
sudo docker compose -p backend up -d --no-deps --no-build check-worker
```

## Periksa integritas PDF saat diproses

Untuk dokumen MinIO yang memiliki `content_sha256`, backend memeriksa
checksum hasil unduhan sebelum ekstraksi teks, pembuatan potongan kalimat,
pembuatan sorotan, dan watermark. Checksum mengacu pada berkas yang
disimpan setelah pemotongan. Berkas dengan status HTTP 200 dan panjang
respons yang benar pun dapat berbeda dari berkas yang diimpor.

Jika checksum berbeda atau transfer terputus, backend mencoba sekali lagi
dari awal dengan objek dan checksum acuan yang sama. Batasnya dua unduhan
untuk satu pembacaan, termasuk saat jenis kegagalannya berubah. Proses ini
tidak membuat antrean atau riwayat tambahan. Log `operation=pdf_read_retry`
menandakan percobaan ulang, yang masih dapat berhasil.

Backend hanya meneruskan berkas yang cocok. Bila checksum tetap berbeda,
log memuat `PDFIntegrityError` dengan operasi `verify_download`. Jika ini
menggagalkan pemeriksaan, cocokkan ID pada pesan pengguna dengan
`error_id` pada log worker. Worker mempertahankan ID kegagalan pertama
yang sudah tersimpan untuk pemeriksaan itu.
Periksa waktu kejadian, kode AL, ukuran objek di penyimpanan, dan checksum
hasil unduhan dari lingkungan worker. Bandingkan dengan checksum tersimpan
sebelum menjalankan ulang indeks. Jangan menimpa checksum acuan berdasarkan
respons yang gagal diverifikasi.

Jika koneksi terputus saat membaca isi objek lalu respons berikutnya gagal
verifikasi, worker mencatat `PDFInterruptedDownload`. Cocokkan jam UTC dan
`s3_request_id` pada baris `pdf_read_retry` dengan log MinIO. Baris
`pdf_read_failed` mencatat percobaan terakhir. Tanda `-` menunjukkan nilai
tidak tersedia atau formatnya tidak dikenali. HTTP 200 saja tidak membuktikan
bahwa respons berasal dari MinIO. Jangan mengirim kunci, URL atau isi respons
untuk penelusuran.

## Menyiapkan pembanding sebelum pemeriksaan

Jalankan dari direktori backend VM setelah memperbarui versi ekstraksi.
Pemeriksaan awal berikut hanya membaca database.

```bash
sudo docker compose -p backend run --rm --no-deps -T backend \
  python -m app.workers.refresh_repository_extraction --pending --dry-run
```

Gunakan `--ids` untuk memilih beberapa ID alumni sebagai uji awal.
Setelah koneksi penyimpanan dan layanan embedding dipastikan berfungsi,
jalankan pembaruan di luar jam sibuk.

```bash
sudo docker compose -p backend run --rm --no-deps -T backend \
  python -m app.workers.refresh_repository_extraction --pending --apply
```

Pemilihan mencakup pembanding aktif dengan versi teks atau potongan yang lama,
teks yang belum tersimpan, atau potongan isi yang belum berhasil diindeks.
Jika kedua versi sudah lama, worker membuat teks dan potongan dari satu
unduhan MinIO yang lolos verifikasi. Vektor kalimat yang tetap sama dapat
digunakan kembali. Perintah ini tidak mengubah PDF atau skor lama.
Periksa entri `failed` dan `incomplete` lalu ulangi pemeriksaan awal.
Setiap dokumen diproses sendiri sehingga pekerjaan yang berhasil tetap tersimpan.

Pemeriksaan ini berlaku pada pembacaan penuh PDF sumber. Riwayat tanpa
checksum tetap memerlukan verifikasi terpisah. Kecocokan checksum hanya
memastikan isi sama dengan berkas acuan dan tidak menjamin berkas bebas
dari malware.

## Pulihkan PDF highlight yang hilang

Gunakan ID pengecekan yang sudah selesai, misalnya `123` dan `124`. Command ini
membuat ulang PDF dari kecocokan yang tersimpan agar skor dan hasil cek tetap
dipertahankan. Status `already_available` berarti PDF tersebut sudah tersedia.

```bash
sudo docker compose -p backend run --rm --no-deps -T backend \
  python -m app.workers.repair_highlighted_pdfs 123 124
```

Untuk memperbarui tampilan PDF yang **sudah tersedia**, tambahkan
`--refresh-existing` dan tuliskan hanya ID yang ingin diperbarui.
Opsi ini mengganti PDF hasil untuk ID terpilih. PDF unggahan asli harus
masih dapat dibaca. Worker memakai kecocokan yang sudah tersimpan tanpa
menghitung ulang skor atau mengirim teks ke layanan embedding.
Jika tidak ada kecocokan sumber atau tidak satu pun sorotan interaktif
berhasil dibuat, PDF yang sudah tersedia tetap dipertahankan.

```bash
sudo docker compose -p backend run --rm --no-deps -T backend \
  python -m app.workers.repair_highlighted_pdfs --refresh-existing 123 124
```

## Salin dan alihkan PDF lama

Inventaris membaca referensi PostgreSQL dan memeriksa PDF di disk, termasuk
file mahasiswa, repositori, highlight, dan cache watermark yang masih ada.

```bash
sudo docker compose -p backend run --rm --no-deps -T backend \
  python -m app.workers.migrate_pdf_storage --dry-run
```

Periksa ringkasan. `local_missing` berarti file perlu diperiksa berdasarkan ID
yang dicetak. `checksum_mismatch` berarti isi file berbeda dari checksum yang
sudah tersimpan. Untuk file yang siap disalin, jalankan migrasi.

```bash
sudo docker compose -p backend run --rm --no-deps -T backend \
  python -m app.workers.migrate_pdf_storage --apply \
  --report /app/uploads/minio-migration/migrasi-01.jsonl
```

Migrasi mencocokkan ukuran dan SHA-256 objek sebelum mengganti referensi
database. ID, skor, dan embedding dipertahankan. Simpan report privat untuk
langkah pembersihan. Jika terputus, jalankan ulang dengan nama report baru.
Migrasi melanjutkan dari referensi lokal yang tersisa dan memakai ulang
salinan objek yang cocok. Simpan report dari setiap percobaan.

## Verifikasi dan ambil kembali ruang disk

Uji satu upload baru dan satu pengecekan, lalu buka PDF highlight lama dan
PDF Top 3 dari Riwayat. Setelah lolos, bersihkan salinan lokal saat layanan
sedang dalam jadwal pemeliharaan. Tunggu pengecekan aktif selesai terlebih dulu.

```bash
sudo docker compose -p backend stop check-worker backend &&
sudo docker compose -p backend run --rm --no-deps -T backend \
  python -m app.workers.migrate_pdf_storage \
  --cleanup-local /app/uploads/minio-migration/migrasi-01.jsonl
```

Pembersihan memeriksa referensi aktif serta mencocokkan isi PDF lokal dengan
objek. Jalankan untuk tiap report migrasi. Mulai lagi layanan setelah
pembersihan, termasuk bila ada file yang perlu diperiksa.

```bash
sudo docker compose -p backend up -d --no-deps --no-build --wait --wait-timeout 120 backend &&
sudo docker compose -p backend up -d --no-deps --no-build check-worker
```

Retensi upload mahasiswa bisa ditambahkan kemudian menggunakan prefix unggahan
dan tanggal upload yang tersimpan di PostgreSQL.
