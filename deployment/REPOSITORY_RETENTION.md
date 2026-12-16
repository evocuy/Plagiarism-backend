# BE-9 – Retensi repositori lama

## Laporan 16 Desember 2026 (WITA)

Keputusan yang diterima mencakup penghapusan PDF lama yang sudah tidak
digunakan. Pemeriksaan dilakukan pada VM aplikasi. Tidak ada penghapusan
rekaman database atau perubahan izin akses dalam pekerjaan ini.

| Lokasi logis | Tindakan 16 Desember | Hasil verifikasi |
|---|---|---|
| Dua folder impor lama batch kedua di VM | Hapus 429 PDF yang cocok dengan checksum arsip | 341 dan 88 PDF dihapus. Kedua folder berisi 0 PDF sesudahnya. |
| Dua folder penolakan batch kedua di VM | Hapus 71 PDF yang ditolak | 59 dan 12 PDF dihapus. Kedua folder berisi 0 PDF sesudahnya. |
| Unggahan yang cocok dengan checksum arsip | Pertahankan sambil menunggu keputusan untuk file yang masih terhubung | Dari 53 rekaman, 42 objek MinIO dan 6 berkas lokal tersedia. Lima sudah tidak ditemukan sebelum tindakan. Setiap rekaman terhubung dengan satu pemeriksaan selesai. |
| Backup database 19 November | Tidak diubah | Status retensi dan akses menunggu pengelola backup. |
| Metadata alumni arsip dan riwayat | Pertahankan relasi dan isi riwayat | Tetap ada 530 metadata arsip, 64 pemeriksaan, 1.278 skor dan 81.253 kecocokan. |
| Repositori pembanding aktif | Pertahankan semua PDF | 443 pembanding aktif. Pengisian judul terpisah menghasilkan 438 judul terbaca dan 5 perlu ditinjau. |

Sebelum penghapusan, pemeriksaan memastikan keempat folder berada di lokasi
impor lama yang dituju, tiada tautan simbolis atau berkas dengan lebih dari
satu tautan fisik, dan aplikasi tidak merujuk langsung ke folder tersebut.
Checksum 500 berkas berbeda dari checksum PDF sebelum maupun sesudah pemotongan
di repositori aktif. Daftar dan identitas berkas diperiksa ulang sebelum
penghapusan. Total ukuran berkas yang dihapus dari folder itu 1.218.585.232
byte. Laporan ini tidak mencakup salinan infrastruktur atau jaminan penghapusan
fisik pada perangkat penyimpanan.

Keputusan sementara untuk riwayat adalah mempertahankan skor, metadata dan
kutipan lama. Penghapusan unggahan yang masih terkait dapat memengaruhi
pemeriksaan ulang dan pembuatan ulang PDF sorotan. Tindakan pada unggahan
tersebut, backup dan kutipan memerlukan keputusan terpisah.

## Acuan sebelum tindakan

Rencana disusun 14 Desember 2026. Angka di bawah adalah acuan audit 12 Desember.

| Lokasi logis | Acuan 12 Desember | Status per 14 Desember | Usulan tindakan setelah ada izin |
|---|---:|---|---|
| Staging impor di VM | 429 PDF | Menunggu verifikasi | Batasi akses ke petugas, cocokkan dengan laporan impor dan ketersediaan PDF terpotong sebelum menentukan retensi. |
| Penolakan impor di VM | 71 PDF | Menunggu verifikasi | Pisahkan dari staging dan kunci akses. Pastikan masa banding atau impor ulang sudah lewat. |
| Unggahan uji mahasiswa | 45 baris cocok menurut checksum, 34 objek MinIO dan 6 berkas lokal tersedia, 5 tidak ditemukan | Belum diklasifikasi ulang | Validasi tujuan unggahan dan hak pemilik. Lindungi akses per akun. Jangan menghapus unggahan hanya berdasarkan kesamaan checksum. |
| Backup database 19 November | Sekitar 123 MB | Retensi perlu keputusan pengelola | Batasi akses, pastikan enkripsi dan tanggal akhir retensi. Uji pemulihan pengganti sebelum memensiunkan backup. |
| Riwayat pemeriksaan lama | 64 pemeriksaan, 1.278 skor, 81.253 kecocokan | Tetap disimpan | Pertahankan ID, skor, halaman dan relasi. Batasi akses ke teks kecocokan lama dan minta persetujuan terpisah untuk redaksi permanen. |
| Metadata alumni arsip | 530 dokumen | Tetap disimpan | Pertahankan referensi historis, keluarkan dari pencarian dan unduhan. Verifikasi jumlah teks atau chunk tersisa. |

## Keputusan sementara untuk riwayat

Pertahankan riwayat beserta skor. Jika kampus menyetujui pengurangan data, usulnya
kosongkan kedua kutipan `source_text` dan `submitted_text` **hanya** pada
kecocokan yang merujuk ke `alumni_archive`. Verifikasi lebih dulu dampak pada
tampilan detail, jumlah kata, dan regenerasi sorotan. Simpan hitungan historis
yang diperlukan sebelum redaksi. Jangan menghapus baris dokumen arsip karena
relasi dapat menghapus skor dan kecocokan secara berantai.

## Inventaris tanpa perubahan data

Jalankan hanya dalam lingkungan yang telah diizinkan. Arahkan argumen ke
folder spesifik yang tidak tumpang tindih. Di container, folder yang diperlukan
dapat dipasang hanya-baca. Jangan memasang seluruh direktori pengguna.

```bash
python -m app.workers.audit_alumni_retention \
  --inbox /audit/import --rejected /audit/rejected --backup /audit/database.dump
```

Parameter folder dan backup dapat diulang. Lokasi yang tidak diberikan tidak
diperiksa. Opsi `--verify-minio` memeriksa keberadaan objek lewat HEAD dengan
izin aplikasi. Tanpa opsi itu, `minio_unchecked` berarti belum diperiksa.
Pencocokan memakai checksum yang sudah tersimpan. Tidak ada pengunduhan PDF
atau pembacaan konten backup. Hitungan staging mencakup semua PDF pada folder
yang ditunjuk. Status hadir tidak membuktikan integritas atau izin akses.
Laporan tidak memuat nama, lokasi fisik, hash atau kutipan. Alat tidak punya
mode menulis, memindah, atau menghapus data.

## Bukti penutupan yang diperlukan

1. Bandingkan hasil inventaris dengan acuan dan telusuri selisih secara internal.
2. Minta persetujuan tertulis untuk setiap kelompok, pemilik data, masa retensi
   dan tindakan yang dipilih. Pisahkan PDF aktif, unggahan mahasiswa, cache
   watermark, versi objek MinIO lama, serta backup yang dikelola pihak lain.
3. Uji akses pengguna setelah pembatasan dan verifikasi hitungan skor serta
   dokumen aktif tetap utuh. Mintakan konfirmasi pengelola backup untuk salinan
   yang tidak dapat diperiksa dari aplikasi.
4. Isi laporan internal per kelompok dengan tanggal WITA, jumlah sebelum dan
   sesudah, status aktual, pelaksana dan bukti. Ringkas hanya agregat di issue.
   Jangan menandai selesai atas dasar hasil simulasi atau keberadaan rencana.
