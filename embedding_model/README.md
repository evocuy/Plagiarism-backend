# Model embedding proposal dan skripsi

Encoder ini menghasilkan vektor 128 dimensi dari n-gram kata dan karakter. Bobot proyeksi diinisialisasi acak, lalu dilatih agar pasangan kalimat yang sepadan lebih dekat daripada contoh pembandingnya. Corpus latihan mencakup entailment dan pembanding dari IndoNLI, sinonim dari Wordnet Bahasa, serta triplet akademik sintetis di direktori `data`. Praproses latihan mengikuti `cleaned_text` yang dikirim backend. [IndoNLI](https://github.com/ir-nlp-csui/indonli#license) · [Wordnet Bahasa dan lisensi MIT](https://github.com/omwn/omw-data/blob/main/wns/msa/LICENSE)

## Latih dan evaluasi

Dari direktori `backend`, gunakan virtual environment backend. Latihan memakai CPU dan dependensi yang sudah tercantum di `requirements.txt`. Run pertama mengunduh data publik dari revisi yang dipatok di kode.

```powershell
.\.venv\Scripts\python.exe -m embedding_model.train
```

Perintah mencetak path checkpoint `.npz` dan laporan metrik `.json`. Keduanya tersedia di `embedding_model/artifacts`. Laporan mencakup pemeringkatan triplet pada IndoNLI expert dan set akademik sintetis terpisah, beserta skor pembanding TF-IDF. Triplet berisi `anchor`, `positive`, dan `negative`. Opsi `--train-triplets` dan `--test-triplets` menerima berkas JSONL dengan format yang sama.

Untuk mengulang evaluasi pasangan teks akademik berbahasa Indonesia dari AR Tilik, unduh bagian *Dataset Parafrase Semantik* dan teruskan path JSON melalui `--benchmark-pairs`. Laporan menambahkan ROC AUC pasangan dan jumlah sumber yang ditemukan dalam lima kandidat teratas. [Dataset AR Tilik](https://tilik.arsetontong.top/benchmark)

## Jalankan layanan lokal

Di terminal pertama, isi `CHECKPOINT.npz` dengan path yang dicetak saat latihan. Layanan mendengarkan di `127.0.0.1` dan mencetak `EMBED_MODEL` yang sesuai dengan isi checkpoint.

```powershell
$env:EMBED_API_KEY = 'embedding-lokal-pengujian'
.\.venv\Scripts\python.exe -m embedding_model.serve .\embedding_model\artifacts\CHECKPOINT.npz
```

Di terminal backend dan worker pengujian, setel variabel berikut sebelum menjalankan proses. Gunakan ID model dari terminal pertama.

```powershell
$env:EMBED_URL = 'http://127.0.0.1:8787/v1'
$env:EMBED_API_KEY = 'embedding-lokal-pengujian'
$env:EMBED_MODEL = 'skripsi-id-ID_DARI_SERVER'
```

Uji pergantian model pada salinan database. Jalankan pengindeksan embedding ulang untuk dokumen alumni yang dipublikasikan melalui `POST /api/documents/embeddings` dengan `document_ids` dan `refresh_embeddings` bernilai `true`. Setiap chunk menyimpan satu vektor, sehingga pengindeksan ulang mengganti vektor sebelumnya. ID dari checkpoint menjaga pencarian pgvector tetap berada di ruang vektor model yang aktif.

Laporan evaluasi mengukur kemiripan dan pemeringkatan pada contoh terbatas. Bandingkan hasil dari dokumen kampus berlabel sebelum menentukan apakah model ini cocok untuk penggunaan aktif, termasuk ambang yang dipakai untuk menyorot kalimat.
