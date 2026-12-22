# Plagiarism Checker - Backend Service

Backend REST API untuk pemeriksaan kemiripan dokumen berbasis FastAPI, PostgreSQL (SQLAlchemy), PyMuPDF, Sastrawi, dan scikit-learn.

Panduan deployment dan batas resource: [deployment/HARDENING.md](deployment/HARDENING.md).

Login mahasiswa SADS dengan pembatasan mata kuliah aktif Seminar/Skripsi/Tugas Akhir:
[deployment/SADS_LOGIN_PILOT.md](deployment/SADS_LOGIN_PILOT.md).

Impersonasi mahasiswa oleh admin melalui NIM dan password khusus, termasuk kontrak frontend:
[deployment/IMPERSONATION.md](deployment/IMPERSONATION.md).

Penggabungan profil mahasiswa ke `users` dan migrasi PostgreSQL:
[deployment/USER_PROFILE_MIGRATION.md](deployment/USER_PROFILE_MIGRATION.md).

CSRF untuk sesi cookie, kesiapan PDF highlight, dan error tanpa detail internal:
[deployment/COOKIE_PDF_ERROR_HARDENING.md](deployment/COOKIE_PDF_ERROR_HARDENING.md).

Impor folder PDF alumni sekaligus embedding, preview, dedup, dan resume:
[deployment/REPOSITORY_IMPORT.md](deployment/REPOSITORY_IMPORT.md).

Pilihan mode admin/mahasiswa dan pengecualian kuota harian akun uji cihuy:
[deployment/CIHUY_LOGIN_MODE.md](deployment/CIHUY_LOGIN_MODE.md).

---

## 📁 Struktur Direktori Backend

```text
backend/
├── app/
│   ├── database/
│   │   └── session.py            # Koneksi database SQLAlchemy engine & session
│   ├── models/
│   │   └── schemas.py            # Model pengguna/profil, dokumen, hasil kemiripan, dan sesi impersonasi
│   ├── routes/
│   │   ├── auth.py               # Endpoint autentikasi, JWT cookie/header, CRUD pengguna, & seeding user
│   │   ├── documents.py          # Endpoint upload file, daftar dokumen, & download/view dokumen
│   │   └── plagiarism.py         # Endpoint analisis kemiripan, highlight, dan riwayat cek
│   ├── services/
│   │   ├── pdf_service.py        # Ekstraksi teks & pemrosesan file PDF
│   │   └── preprocessing_service.py # Normalisasi teks, tokenisasi, n-gram, & komparasi kemiripan
│   └── main.py                   # Entry point aplikasi FastAPI, inisialisasi CORS, auto-create tables
├── uploads/                      # Direktori penyimpanan file upload (PDF/dokumen)
├── .env.example                  # Template variabel environment
├── .env                          # Konfigurasi environment lokal (jangan di-commit)
├── Dockerfile                    # Container definition untuk backend
├── requirements.txt              # Daftar dependensi Python
└── README.md                     # Panduan setup & dokumentasi backend
```

---

## ⚙️ Persyaratan Sistem

- **Python**: Versi 3.12 atau lebih baru (sesuai image deployment)
- **PostgreSQL**: Versi 13+ (bisa dijalankan via Docker)
- **Virtual Environment** (`.venv`)

---

## 🚀 Panduan Setup & Menjalankan Backend

### 1. Masuk ke Direktori Backend
Buka terminal dan navigasikan ke folder backend:
```bash
cd backend
```

### 2. Buat & Aktifkan Virtual Environment
- **Windows (PowerShell)**:
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\Activate.ps1
  ```
- **Linux / macOS**:
  ```bash
  python3 -m venv .venv
  source .venv/bin/activate
  ```

### 3. Install Dependensi
```bash
pip install -r requirements.txt
```

### 4. Konfigurasi Environment (`.env`)
Salin file `.env.example` menjadi `.env`:
```bash
cp .env.example .env
```
Sesuaikan konfigurasi koneksi database di `.env`:
```env
APP_ENV=development
DATABASE_URL=postgresql://<db_user>:<db_password>@localhost:5432/<db_name>
UPLOAD_DIR=uploads
CORS_ORIGINS=http://localhost:3000,http://localhost:3001,http://127.0.0.1:3000,http://127.0.0.1:3001
JWT_SECRET_KEY=ganti_dengan_random_secret_key_anda
JWT_EXPIRE_MINUTES=60
```

> 💡 **Info Database & Migrasi:**
> Backend membuat tabel dan memperbarui kolom runtime saat startup. Akun admin
> `cihuy` hanya dibuat jika belum ada dan `BOOTSTRAP_ADMIN_PASSWORD` diisi dengan
> password unik minimal 12 karakter. Akun yang sudah ada tidak ditimpa.

### 5. Jalankan Server API
Jalankan backend menggunakan `uvicorn`:
```bash
uvicorn app.main:app --reload --port 8000
```
Server akan aktif di:
- **Base URL**: `http://localhost:8000`
- **Interactive Swagger Docs**: `http://localhost:8000/docs`
- **ReDoc**: `http://localhost:8000/redoc`

---

## 👥 Akun Bawaan (Default Seed Accounts)

Tidak ada password bawaan dalam kode. Untuk database baru, isi
`BOOTSTRAP_ADMIN_PASSWORD` di `.env` saat bootstrap admin `cihuy`, lalu kosongkan
setelah akun berhasil dibuat. Mahasiswa dapat dibuat melalui login SADS atau
impersonasi yang memenuhi syarat; admin juga dapat membuat akun lokal.
---

## 📌 Ringkasan Endpoint Utama

- **Health Check**: `GET /api/health`
- **Auth**:
  - `POST /api/auth/login` (Mendukung JWT via response body & session cookie)
  - `GET /api/auth/me` (Cek info profil user yang sedang login)
  - `POST /api/auth/logout`
  - `POST /api/auth/refresh` (Cookie refresh + refresh CSRF, tanpa Bearer)
  - `GET /api/auth/users` (Admin only)
  - `POST /api/auth/users` (Admin only)
- **Dokumen**:
  - `POST /api/documents/upload` (Upload file PDF)
  - `GET /api/documents` (Daftar dokumen)
  - `GET /api/documents/{id}/file` (Download/preview file)
- **Plagiarism**:
  - `POST /api/plagiarism/check` (Jalankan pemindaian plagiarisme dokumen)
  - `GET /api/plagiarism/reports/{document_id}` (Detail hasil analisis per dokumen)
  - `GET /api/plagiarism/check/{id}/status` (Status pemrosesan)

Setiap login berhasil otomatis menerbitkan cookie refresh HttpOnly dengan
tenggat 3 hari sejak login. Client memakai cookie itu untuk memperbarui access
JWT pendek. Detail CSRF, rotasi, logout, SADS, dan pemulihan impersonasi ada di
[panduan refresh token](deployment/REFRESH_TOKENS.md).

## Repositori alumni dan penghapusan alur pembimbing

Role aktif adalah `admin` dan `mahasiswa` (`super_admin` lama tetap diperlakukan
sebagai admin). Tidak ada lagi penugasan pembimbing atau approval dokumen.
`POST /api/auth/users` hanya menerima role mahasiswa/admin; endpoint
`GET /api/auth/users/dosen` dan `PATCH /api/plagiarism/check/{id}/approval` dihapus.
Field pembimbing, approval, catatan reviewer, serta counter review dashboard
dihapus dari kontrak API. Frontend harus diperbarui bersama versi backend ini.

Admin mengimpor dokumen alumni melalui `POST /api/documents/upload`. Admin
bertanggung jawab memastikan asal dokumen dari alumni yang sudah lulus;
aplikasi belum terhubung ke layanan verifikasi kelulusan kampus. Sumber harus
memiliki `source_origin=alumni`, tanpa pemilik mahasiswa, berstatus published,
dan belum dihapus. Dokumen mahasiswa selalu `source_origin=student` dan draft,
termasuk dokumen lama yang pernah disetujui. Pemeriksaan tetap membandingkan
proposal dengan proposal dan skripsi dengan skripsi.

Pada `GET /api/dashboard/summary`, field `document_count` untuk admin/super_admin
menghitung dokumen repositori yang memenuhi syarat pembanding tersebut, meliputi
proposal dan skripsi. Unggahan mahasiswa, draft alumni, dan soft delete tidak
dihitung. Untuk sesi mahasiswa (termasuk mode mahasiswa cihuy), field ini tetap
menghitung unggahan aktif milik akun sendiri. Counter hasil pengecekan memakai
cakupannya sendiri. Frontend dapat tetap memakai endpoint dan nama field yang
sama untuk scorecard dokumen repositori admin.

Jika sumber sejenis belum tersedia, proses selesai dengan
`comparison_status=no_comparison_sources`, skor/teks persentase pada API bernilai
null, dan pesan bahwa kemiripan belum dapat ditentukan. `available` berarti
pembanding tersedia. Frontend menampilkan kondisi ini secara eksplisit.

Saat startup, migrasi PostgreSQL menyimpan metadata pembimbing/review lama ke
`legacy_workflow_archive`, menonaktifkan akun dosen serta mencabut sesinya,
kemudian menghapus tabel/kolom workflow lama. Dokumen, hasil pemeriksaan, dan
skor lama dipertahankan. Impor lama tanpa pemilik diklasifikasikan alumni satu
kali; daftar impor tersebut tetap perlu ditinjau admin sesuai asal dokumennya.
Migrasi dapat diulang dan tidak menerbitkan kembali dokumen mahasiswa.
Perubahan ini dikembangkan lokal; VM belum diperbarui.

## Penyaringan judul dan posisi highlight

Pemeriksaan baru mengabaikan judul struktur yang dikenali, seperti `BAB I`,
`PENDAHULUAN`, `Latar Belakang`, dan subbab bernomor pendek. Penyaringan berlaku
pada baris judul tersendiri; isi paragraf Bab I dan latar belakang tetap dihitung.
Deteksi memakai pola judul umum, sehingga format judul khusus perlu dievaluasi
dengan contoh PDF kampus. TF-IDF dan cosine similarity tetap menjadi algoritma
skor dokumen. Skor tersebut menunjukkan kemiripan, bukan putusan plagiarisme.

Highlight memakai posisi frasa pada teks halaman yang telah disaring dan
koordinat kata PDF. Frasa sama di lokasi lain tidak otomatis ikut ditandai.
Batas minimum kecocokan tetap 3 token hasil preprocessing dan kini berlaku juga
pada jalur kalimat identik. Kalimat utuh memerlukan skor minimal 0.70 serta
teks identik setelah normalisasi ringan; segmen frasa identik dapat ditandai
di bawah skor kalimat itu. Angka tersebut adalah aturan teknis saat ini,
bukan ambang resmi kampus. Menambah kata minimum perlu pengujian akurasi.

Ekstraksi versi 5 mengenali bagian akhir dokumen dari judul tersendiri
di awal halaman setelah BAB terakhir yang diwajibkan. Rujukan ke lampiran
di dalam paragraf tetap diperiksa. Bilangan ribuan seperti `187.100 jiwa`
tetap masuk teks isi. Vektor pembanding versi 3 dan 4 masih dapat dipakai
untuk pencarian awal selama transisi. Teks dan kalimat sumber terpilih
diperbarui saat digunakan. [Perbarui indeks sumber yang terdampak](deployment/REPOSITORY_IMPORT.md#perbarui-indeks-dokumen-terpilih)
sebelum menguji hasil baru. Riwayat, skor tersimpan, dan PDF lama tetap ada.

Frontend tetap dapat memakai endpoint hasil dan PDF yang sama. Respons detail
kecocokan menambahkan `page_start_position` dan `page_end_position`, yaitu offset
karakter pada teks halaman yang sudah disaring. Field `start_position` dan
`end_position` tetap relatif terhadap kalimat asal.

## Hitungan pada detail pemeriksaan

Startup API menambah kolom opsional `plagiarism_checks.report_statistics`.
Gunakan field berikut dari `GET /api/plagiarism/check/{id}/matches`.

| Tampilan | Field | Arti |
| --- | --- | --- |
| Kata naskah | `submission_summary.word_count` | Jumlah kelompok karakter yang dipisahkan spasi di teks isi setelah penyaringan judul struktur. |
| Potongan kalimat | `submission_summary.sentence_count` | Jumlah potongan isi yang lolos pemrosesan. Potongan dibatasi halaman, minimal 3 kata dan 20 karakter, serta masih berisi teks setelah pembersihan. |
| Kata tersorot | `highlight_summary.highlighted_word_count` | Kata pada posisi dan halaman unik yang berhasil diberi sorotan. Angka dengan tanda baca dalam satu kata PDF terhitung satu kali. |
| Dasar hitung | `highlight_summary.highlighted_word_count_basis` | `rendered_pdf_words` untuk sorotan yang terukur di PDF, `estimated_from_matches` untuk perkiraan dari rentang teks. |
| Kecocokan semua sumber | `total_plagiarized_sentences`, `highlight_summary.detected_word_count` | Satu rentang teks dapat cocok dengan banyak sumber. Tiap sumber menyumbang kecocokan tersendiri. |

Pada riwayat lama, `submission_summary` dapat bernilai `null`. Tampilkan
“Belum tersedia” dan beri label “Perkiraan” bila dasar hitung berupa
`estimated_from_matches`. Hindari memakai total per sumber sebagai jumlah
kata atau kalimat di unggahan. Jika judul unggahan atau semua judul sumber
tidak terbaca, tampilkan `title_similarity.message` bila tersedia.

Untuk unggahan identik milik akun yang sama, backend dapat memakai kembali
daftar ID kandidat dari pemeriksaan selesai yang unggahannya masih aktif.
Syaratnya meliputi checksum lengkap, jenis dokumen, himpunan dan checksum
sumber yang memenuhi syarat, versi ekstraksi, batas kandidat dan pengaturan
pencarian yang sama. Peringkat dengan skor seri memakai ID sumber terkecil
lebih dulu. Skor, kecocokan, dan PDF dihitung ulang setiap pemeriksaan.

## Skor isi dan kalibrasi BE-6

Pemeriksaan repositori baru memilih kandidat dari seluruh prodi dengan
jenis dokumen yang sama. Kandidat isi tetap dipilih lewat pencarian vektor
atau pencarian TF-IDF cadangan. Perbandingan judul berjalan terpisah.

Untuk setiap pasangan naskah dan kandidat, backend memisahkan kalimat dan
halaman lebih dulu agar pasangan kata tidak melintasi batas itu. Selanjutnya
backend membersihkan teks BAB,
mengubah huruf menjadi kecil, membuang karakter selain huruf dan spasi,
merapikan spasi dan menghapus stopword. Stemming tidak aktif secara bawaan.
Model `pair_tfidf_unigram_bigram_logtf_v1` membentuk fitur kata tunggal
dan pasangan kata yang berurutan **sesudah pembersihan**. Bobot untuk
fitur yang muncul sebanyak `f` kali adalah
`(1 + ln(f)) × (1 + ln(3 / (1 + df)))`. Nilai `df` menghitung berapa
dari dua dokumen yang memuat fitur itu. Bobot dinormalisasi dengan norma L2.
Skor pasangan adalah hasil kali titik dua vektor tersebut. Ambil skor
tertinggi di antara kandidat yang berhasil dibandingkan, lalu kalikan 100
untuk tampilan persen. Jika sumber tidak tersedia, skor tetap tidak tersedia.

Pasangan kata membedakan naskah dengan topik sama tetapi susunan berbeda.
Frekuensi logaritmik membatasi dominasi istilah berulang. IDF per pasangan
memungkinkan evaluasi tanpa membaca ulang semua isi repositori untuk setiap
unggahan. Kelemahannya, kata umum di seluruh kampus tidak mendapat penurunan
bobot berdasarkan frekuensi di kampus.

Di `GET /api/plagiarism/check/{id}/matches`, tampilkan `score_explanation`
bersama skor. `source_code` menunjuk kandidat terbaik. `shared_words` dan
`shared_word_pairs` menghitung fitur unik bersama. `word_contribution` dan
`word_pair_contribution` dijumlahkan untuk memperoleh skor pada skala 0–1
dengan toleransi pembulatan. Sorotan memerlukan kecocokan frasa pada teks
asli sehingga luas sorotan dapat berbeda dari skor. Gunakan penjelasan
ini sebagai informasi kemiripan, tanpa menyimpulkan plagiarisme.

Skor lama tidak dihitung ulang. Nilai `score_explanation` bisa `null` untuk
riwayat lama, tanpa pembanding, atau perbandingan langsung dua dokumen
yang masih memakai perhitungan kata tunggal. Saat membandingkan dua versi,
gunakan naskah dan kandidat yang sama. Tes sintetis di
`tests/test_content_calibration.py` mencakup salinan, penggantian objek,
topik serupa, urutan terbalik dan topik berbeda. Validasi dengan paket
berlabel dari tester masih diperlukan sebelum menetapkan target kampus.

## Membaca sumber sorotan

Pada pemeriksaan baru, `GET /api/plagiarism/check/{id}/matches` memuat
`results[].matches[].page_number` untuk halaman unggahan. Lokasi pembanding
memakai `source_page_number` dan `source_chapter` (misalnya `bab_2`).
Halaman pertama PDF sumber **setelah pemotongan** dihitung sebagai 1 (cover).
Nomor cetak yang tertera di halaman bisa berbeda. Kode `AL-{id dokumen}`
tetap sama walau peringkat berganti. Lokasi yang tidak terekam pada hasil lama
tetap `null`. Jangan menggantinya dengan nomor halaman unggahan.

Di `GET /api/plagiarism/check/{id}/top-matches`, `matched_page_numbers`
merujuk ke unggahan dan `source_matched_page_numbers` ke PDF pembanding.
PDF pembanding tetap memakai watermark dan pemeriksaan izin pengguna.
Di pembaca PDF bawaan Chrome dan Edge, arahkan kursor ke tulisan yang
disorot. Kotak biru kecil menampilkan kode, BAB, dan halaman sumber di
pinggir baris. Pada baris selebar halaman, kotak dapat muncul di bawah atau
di atas teks. Kotak hilang saat kursor keluar. Jika ruang cukup, hingga
tiga label juga dicetak di margin untuk pembaca tanpa dukungan hover.
Tanda `+N` menunjukkan jumlah sumber lain. Daftar lengkap tersimpan pada
anotasi PDF (`/Subj` dan `/RC`) dan tersedia lewat `/matches`.

Backend menggunakan tampilan rollover bawaan PDF (`/AP/R` dan `/MK/RI`),
tanpa JavaScript atau aksi kirim data. Kolom `/Contents` sorotan tetap
kosong agar Chrome tidak membuka kotak kuning berukuran tetap. PDF lama
mempertahankan tampilan sebelumnya sampai
[dibuat ulang dari kecocokan tersimpan](deployment/MINIO_PDF_STORAGE.md#pulihkan-pdf-highlight-yang-hilang).

## Batas data embedding

Pengindeksan, pengulangan batch gagal, dan pengindeksan ulang hanya mengirim
teks bersih dari potongan dengan nomor halaman di atas 1. Potongan tanpa
nomor halaman dilewati. Ini juga berlaku untuk dokumen tanpa cover.
Filter ini tidak menghapus data yang pernah dikirim atau identitas yang
mungkin disebut dalam isi BAB.

Menurut konfirmasi tim proyek pada 16 Desember 2026, pihak kampus mengelola
layanan embedding di VM kampus. Layanan langsung membuang teks masukan setelah
menghasilkan vektor. Backend pemeriksa tetap menyimpan potongan teks dan vektor
yang diperlukan untuk pencarian dan pencocokan di PostgreSQL. Konfirmasi ini
mencakup layanan embedding. Kebijakan log perantara dan backup infrastruktur
belum diaudit secara terpisah.

Layanan inferensi sudah berada di kampus. Untuk membatasi jalur pengiriman,
operator dapat memakai endpoint internal dengan TLS dan autentikasi, membatasi
akses ke API dan worker yang memerlukannya, dan menonaktifkan pencatatan isi
permintaan. Uji model, dimensi dan urutan vektor pada data sintetis sebelum
mengganti endpoint. Perubahan bobot model memerlukan indeks ulang dengan
identitas versi baru.

## Respons dan status indexing embedding

Layanan embedding harus mengembalikan `index` integer unik untuk setiap input
batch. Backend memasangkan vektor berdasarkan indeks tersebut meskipun urutan
respons berubah. Respons dengan indeks hilang/duplikat, jumlah vektor tidak
sesuai, vektor kosong/tidak valid, atau dimensi batch tidak konsisten ditolak.

Status dan ringkasan dari `ensure_document_embeddings` dihitung dari seluruh
chunk setelah proses indexing. `completed` hanya diberikan jika tidak ada
chunk yang masih pending atau gagal. Kegagalan lama tetap dihitung saat batch
lain dilanjutkan; `refresh_embeddings=true` pada endpoint indexing dapat dipakai
untuk mencoba ulang chunk gagal. Counter di `index_result` tetap menunjukkan
pekerjaan pada percobaan tersebut. Endpoint dan format request tidak berubah.

## PDF top tiga pembanding dengan watermark

`GET /api/plagiarism/check/{check_id}/top-matches` menambahkan `pdf_available`,
`pdf_watermarked`, dan `pdf_url` pada setiap hasil. Jika tersedia, `pdf_url`
menunjuk ke `GET /api/plagiarism/check/{check_id}/sources/{source_document_id}/pdf`.
Endpoint mengembalikan PDF inline dengan logo kampus transparan di setiap
halaman. Hanya pemilik hasil atau admin yang dapat mengakses tiga sumber dengan
skor tertinggi setelah proses selesai; sumber harus masih menjadi dokumen
alumni yang aktif. Dokumen asli tidak diubah. Salinan watermark disimpan di
`uploads/watermarked/` dan dipakai ulang; file lama di direktori tersebut dapat
dihapus saat pemeliharaan karena akan dibuat kembali bila diperlukan.

Frontend mengambil `pdf_url` dengan header `Authorization: Bearer <token>`,
memeriksa status HTTP, lalu membuka atau menampilkan hasil `Blob` melalui object
URL. Membuka URL langsung di tab baru tidak otomatis menyertakan token Bearer
yang tersimpan di localStorage. Tangani `403`, `404`, `409`, `503`, dan `504`,
serta revoke object URL ketika tidak diperlukan. Opsi backend
`WATERMARK_MAX_CONCURRENT` (default 2) dan `WATERMARK_TIMEOUT_SECONDS`
(default 120) membatasi pembuatan PDF pada proses terpisah.
