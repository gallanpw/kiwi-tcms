# kaspin kiwi (MCP)

Salin test case dan test run dari **Zebrunner** ke **Kiwi TCMS**, atau impor test case dari file `.csv` / `.xlsx` / `.json`, lewat AI (Claude, Codex, Copilot, Gemini).

Cara kerja: server MCP ini di-hosting di server Kiwi (`https://<domain-kiwi>/mcp`). QA tidak memasang apa pun, cukup menempel config di AI-nya, mirip MCP Zebrunner. Kredensial tiap QA dikirim lewat header, jadi **author case = QA tersebut** dan izin Kiwi tetap berlaku.

## Tool

| Tool | Fungsi |
|---|---|
| `check_connection(zebrunner_url?)` | Cek login Kiwi dan akses Zebrunner. Jalankan ini pertama kali. |
| `import_from_zebrunner(url, dry_run=true)` | URL suite (`?suiteId=`): case dari suite itu dan semua child-nya; suite induknya hanya dibuat sebagai plan kosong (case milik induk tidak ikut, tempel URL induknya untuk itu). URL case (`?caseId=`): satu case + plan kosong untuk rantai suite induknya. |
| `backfill_from_zebrunner(url, dry_run=true)` | Lengkapi cadangan lama dari URL suite (`?suiteId=`) atau case (`?caseId=`). Pratinjau dulu, lalu tulis setelah pengguna setuju. |
| `sync_test_cases_from_zebrunner(url, dry_run=True, overwrite_conflicts=False)` | Pratinjau dan terapkan perubahan case dan suite ke Kiwi dari URL project, suite beserta turunannya, atau satu case. |
| `import_test_run_from_zebrunner(url, dry_run=true)` | Cadangkan satu test run beserta hasil dan screenshot-nya ke Kiwi dari URL `https://<workspace>/projects/KEY/test-runs/395`. Pakai URL yang sama untuk memperbaiki cadangan lama. Pratinjau dulu, tulis setelah pengguna setuju. |
| `sync_test_run_from_zebrunner(url, dry_run=true, remove_missing=false)` | Salin perubahan terbaru dari Zebrunner ke cadangan run yang sudah selesai di Kiwi. Pratinjau dulu, tulis setelah pengguna setuju. |
| `list_test_run_changes(project)` | Cari run yang belum dicadangkan, belum selesai diimpor, atau memiliki perubahan case dan status. Hanya membaca. |
| `backup_coverage(project?, suite?, show_all=false, refresh=false)` | Lihat cakupan cadangan case, suite, dan run Zebrunner di Kiwi. Hanya membaca. |
| `get_file_format()` | Format kolom CSV/XLSX/JSON, supaya AI bisa memetakan spreadsheet apa pun. |
| `import_cases(cases, product, dry_run=true)` | Import data langsung (maks 100 case per panggilan; file lebih besar dikirim bertahap). |
| `import_csv_text(csv_text, product, dry_run=true)` | Import isi CSV (maks 100 case). |
| `get_import_status(job_id)` | Progres impor besar atau laporan cakupan cadangan. |
| `search_test_case(product, query?, category?, key?, status?, limit=20)` | Cari case yang sudah ada di Kiwi; hanya membaca, maks 100 hasil. |
| `create_test_case(product, cases, dry_run=true)` | Buat case baru di Kiwi (maks 100); pratinjau dulu, draft (PROPOSED) secara default, key opsional. Product harus sudah ada; tool ini tidak membuat Product. |
| `create_test_case_csv(product, csv_text, dry_run=true)` | Buat case baru dari tabel CSV/Excel/Google Sheets yang dibaca AI dan dikirim sebagai teks (maks 100 case, 1.000.000 karakter). |
| `get_create_format()` | Format tabel tetap untuk case baru; baca sebelum memakai `create_test_case_csv`. Hanya membaca. |
| `get_test_case(product, case_id)` | Baca satu case beserta tag dan bagian teksnya; product harus memiliki case tersebut. |
| `update_test_case(product, case_id, title?, priority?, status?, description?, preconditions?, postconditions?, steps?, dry_run=true)` | Ubah satu case yang sudah ada; field yang tidak dikirim tetap, pratinjau dahulu. |
| `delete_test_case(product, case_id, permanent=false, dry_run=true)` | Nonaktifkan satu case di product pemiliknya. Penghapusan permanen bersifat opsional dan dibatasi; pratinjau dahulu. |

Aturan main:
- `dry_run=true` adalah default: hanya melaporkan apa yang akan dibuat. Tulis ke Kiwi dengan `dry_run=false` setelah laporan dicek.
- Aman diulang: case yang sudah ada dilewati (dikenali dari tag key, mis. `KPWEB2-12`).
- Lebih dari 30 case berjalan sebagai job latar belakang; AI memantau lewat `get_import_status`. Batas 1.000 case per import.
- Suite Zebrunner dipetakan: project -> Product, suite -> Test Plan (bertingkat), judul suite -> Category, key -> Tag, draft -> status PROPOSED.

## Melengkapi cadangan test case

Impor Zebrunner menyalin gambar dari lampiran case, lampiran step, dan tautan gambar di teks. Satu UUID disalin sekali per case. Gambar yang berhasil dikonfirmasi di Kiwi memakai tautan relatif di teks. Gambar SVG, file di atas 5 MB, file tanpa metadata, dan file selain gambar dilewati dan dilaporkan. Pratinjau membaca metadata tanpa mengunduh isi file.

`qaseTags` dan `testCategory` menjadi tag Kiwi. Nama tag lebih dari 255 karakter atau berbentuk key case dilewati dan dilaporkan. `qaseParameters` disimpan dalam blok kode di bagian **Description**. Deskripsi suite ditambahkan ke teks plan.

Requirements Zebrunner mengisi kolom **Requirements** case (batas 255 karakter; daftar yang lebih panjang ditulis lengkap di **Notes**). `severity` dan `qaseSeverity` menjadi tag `severity:<nilai>`, flag deprecated menjadi tag `deprecated`, dan automation state selain `Manual` atau `Not Automated` menjadi tag `automation:<nilai>`. Custom field lain yang bernilai non-default masuk kolom **Notes**. Kolom Requirements atau Notes yang sudah terisi tidak ditimpa dan dilaporkan.

Untuk cadangan lama, jalankan `backfill_from_zebrunner(url, dry_run=true)` dengan URL suite atau case. Periksa perubahan yang ditampilkan, lalu ulangi dengan `dry_run=false`. Tool mencocokkan case lewat tag key dalam product yang sama dan melewati case yang hilang, ambigu, atau berstatus DISABLED. Tag dan lampiran yang belum ada bisa ditambahkan meskipun teks case sudah diedit. Teks case hanya diperbarui jika masih cocok dengan hasil impor dari sumber sekarang. Deskripsi plan hanya ditambahkan jika teksnya masih persis penanda impor lama. Ulangi URL yang sama untuk melanjutkan pekerjaan yang terputus. Batas 1.000 case dan pemantauan lewat `get_import_status` berlaku juga untuk backfill.

Akun QA perlu izin `attachments.add_attachment`, `attachments.view_attachment`, `testcases.add_testcasetag`, `testcases.change_testcase`, dan `testplans.change_testplan`. Izin `management.view_tag` dipakai untuk mengecek tag yang sudah terpasang. Pembuatan nama tag baru memerlukan `management.add_tag`.

**Dengan konfigurasi web server saat ini, file unggahan dilayani dari path media tanpa login. Siapa pun yang memiliki URL file dapat mengunduhnya.**

## Sinkronisasi test case dan suite

Jalankan `sync_test_cases_from_zebrunner(url)` untuk meninjau perubahan. Setelah pengguna setuju, ulangi dengan `dry_run=false` untuk menerapkan perubahan di Kiwi. Gunakan `overwrite_conflicts=true` hanya untuk URL satu case (`?caseId=N`) jika pengguna secara eksplisit meminta nilai Zebrunner menggantikan edit Kiwi. URL project dan suite mengembalikan ID job. Pantau lewat `get_import_status` dan tampilkan laporan apa adanya. Jika ada kegagalan, jalankan ulang URL yang sama untuk melanjutkan.

Case yang masuk trash di Zebrunner dinonaktifkan di Kiwi. Jika dipulihkan di Zebrunner, case yang dinonaktifkan oleh sinkronisasi kembali ke status Kiwi sebelumnya. Suite yang hilang hanya dinonaktifkan jika plan kosong dan tidak punya turunan. Case yang hilang hanya dilaporkan. Komentar internal mencatat nilai yang disinkronkan, dan tag internal pada plan mencatat pergantian nama agar kategori tetap bisa diperbarui saat proses dilanjutkan.

Izin baca Kiwi untuk pratinjau mencakup `management.view_product`, `management.view_tag`, `management.view_priority`, `testplans.view_testplan`, `testcases.view_testcase`, `testcases.view_testcasestatus`, `testcases.view_category`, `attachments.view_attachment`, dan `django_comments.view_comment`.

Izin tambahan untuk menulis bergantung pada perubahan yang diterapkan.

- Case dan kategori memerlukan `testcases.add_testcase`, `testcases.change_testcase`, `testcases.add_category`, dan `django_comments.add_comment`.
- Plan dan tautan case memerlukan `testplans.add_testplan`, `testplans.change_testplan`, `testcases.add_testcaseplan`, dan `testcases.delete_testcaseplan`. Izin terakhir hanya dipakai untuk melepas tautan case dari plan suite lama.
- Tag dan lampiran memerlukan `testcases.add_testcasetag`, `testplans.add_testplantag`, `management.add_tag`, dan `attachments.add_attachment`.
- Plan baru memerlukan `testplans.view_plantype` dan `management.view_version`. Jika product atau versi belum ada, izin yang dipakai mencakup `management.view_classification`, `management.add_classification`, `management.add_product`, dan `management.add_version`.

## Mencadangkan satu test run

Product Kiwi bernama sama dengan key project Zebrunner harus sudah ada. Semua test case dicocokkan lewat tag key dalam product itu, termasuk draft dan DISABLED. Untuk key yang hilang, jalankan `import_from_zebrunner` terlebih dahulu. Perbaiki tag ambigu sebelum menulis.

Tool memilih plan terdalam yang mencakup langsung semua case, lalu leluhur bersama terdalam. Jika keduanya tidak tersedia, tool memakai atau membuat plan tingkat atas `Zebrunner Test Runs`. Build aktif `unspecified` harus ada pada versi plan. Tool menyalin konfigurasi, environment, milestone, komentar hasil, dan gambar. Screenshot di komentar dan lampiran gambar disimpan pada execution masing-masing. Gambar SVG dan file di atas 5 MB tidak didukung. Pratinjau hanya membaca metadata file. Issue dan durasi tidak disalin. Gunakan `sync_test_run_from_zebrunner` untuk menyalin perubahan hasil setelah impor. Ulangi impor yang terputus dengan URL yang sama untuk melanjutkannya.

Untuk memperbaiki cadangan yang sudah selesai, pratinjau dengan URL run yang sama, lalu jalankan dengan `dry_run=false` setelah pengguna setuju. Tool mengunggah gambar yang belum ada dan mengganti tautan yang rusak pada komentar yang masih cocok dengan hasil impor. Komentar lama dihapus setelah komentar baru dipastikan tersimpan. Komentar yang berbeda dari hasil impor dibiarkan. Komentar pengganti memakai nama akun yang menjalankan perbaikan dan waktu perbaikan. Jika akun itu superuser, Kiwi mempertahankan penulis dan tanggal lama.

`KIWI_TEST_RUN_USER` menentukan executor Kiwi, default `admin`. Isinya username atau ID pengguna Kiwi dan wajib diisi. Kiwi memvalidasi akun saat penulisan. Jika executor tidak dikenal, run gagal dibuat dan plan cadangan yang baru dibuat bisa tertinggal kosong. Executor menjadi manager dan default tester run, serta assignee dan tester untuk hasil selain Untested. Login dan izin penulisan tetap memakai akun QA yang memanggil tool. Akun dalam grup Tester dapat memakai tool melalui JSON-RPC tanpa akses staff.

Untuk menyalin gambar, akun QA perlu `attachments.add_attachment` dan `attachments.view_attachment`. Untuk mengganti komentar, akun QA perlu `django_comments.add_comment`, `django_comments.view_comment`, dan `django_comments.delete_comment`.

| Zebrunner | Kiwi |
|---|---|
| Passed | PASSED |
| Passed with notes | PASSED WITH NOTE |
| Pass With Note | PASSED WITH NOTE |
| Passed W/Note | PASSED WITH NOTE |
| Failed | FAILED |
| Retest | RETEST |
| Blocked | BLOCKED |
| Skipped | WAIVED |
| Untested | IDLE |
| In Progress (Sedang Berjalan) | RUNNING |
| Aborted / System Error (Error Sistem/Env) | ERROR |
| Known Issue (Masalah Diketahui) | KNOWN ISSUE |
| Invalid | INVALID |
| To Be Discuss | TO BE DISCUSS |

Administrator perlu membuat status `KNOWN ISSUE`, `INVALID`, dan `TO BE DISCUSS` jika dibutuhkan dan belum ada. Status Zebrunner yang tidak dikenal atau status Kiwi yang dibutuhkan tetapi belum tersedia akan memblokir penulisan. Jika jumlah execution dan file melebihi 30, tool berjalan di latar belakang dan dipantau lewat `get_import_status`. Batasnya 1.000 case per run.

## Menyinkronkan cadangan test run

Gunakan `list_test_run_changes(project)` dengan key project Zebrunner. Tool ini memerlukan `ZEBRUNNER_URL` dan berjalan sebagai job melalui `get_import_status`. Laporan membandingkan keanggotaan case dan statusnya, serta menunjukkan jumlah hasil Untested untuk run yang belum dicadangkan atau berbeda. Perubahan komentar dan screenshot perlu dicek lewat pratinjau sync.

Pratinjau `sync_test_run_from_zebrunner(url)`, lalu ulangi dengan `dry_run=false` setelah pengguna setuju. Sync memperbarui status, menambahkan execution untuk case yang sudah ada di Kiwi, serta menyalin komentar, gambar yang didukung, dan properti konfigurasi yang belum ada. Hasil edit manual dipertahankan. Perbedaan judul hanya dilaporkan. Aktifkan `remove_missing=true` hanya atas permintaan eksplisit pengguna. Penghapusan execution yang memenuhi syarat bersifat permanen, termasuk komentar dan lampirannya. Batas 1.000 case dan pemantauan job lewat `get_import_status` berlaku juga untuk sync.

Kedua tool memerlukan `management.view_product`, `management.view_tag`, `testruns.view_testrun`, dan `testruns.view_testexecution`. Sync juga memerlukan `testruns.view_testexecutionstatus`, `testruns.view_property`, `testcases.view_testcase` (untuk riwayat case baru), `django_comments.view_comment`, dan `attachments.view_attachment` sesuai data yang diperiksa. Untuk menulis, beri `testruns.change_testexecution`, `testruns.add_testexecution`, `testruns.add_property`, `django_comments.add_comment`, dan `attachments.add_attachment` sesuai perubahan. Penghapusan memerlukan `testruns.delete_testexecution`.

## Melihat cakupan cadangan

> Pakai kaspin-kiwi. Berapa persen sudah dibackup di semua project?

> Tampilkan progres cadangan KPWEB, termasuk suite yang sudah lengkap.

> Cek cadangan suite ini dengan data Zebrunner terbaru. https://example.zebrunner.com/projects/KPWEB/test-cases?suiteId=8

```text
KPAPI   case 0/12 (0%)         suite 0/3 (0%)       run 0/0 (-)
KPWEB   case 1425/5000 (28%)   suite 165/301 (54%)   run 3/40 (7%), 1 terpotong
TOTAL   case 1425/5012 (28%)   suite 165/304 (54%)   run 3/40 (7%), 1 terpotong
Data Zebrunner: diambil baru saja. refresh=true untuk ambil ulang. Data Kiwi dibaca langsung.
```

Suite lengkap jika semua case aktif dan plan di seluruh cabangnya sudah ada di Kiwi. Baris `TOTAL` menjumlahkan project yang berhasil dilaporkan. Jika ada project yang gagal, label `TOTAL` menunjukkan jumlah project yang berhasil.

Gunakan `show_all=true` untuk menampilkan suite lengkap dan `refresh=true` untuk mengambil ulang data Zebrunner sebelum cache 2 jam kedaluwarsa. Jika tool memberi ID job, `get_import_status` menunggu hingga 20 detik untuk laporan coverage dan langsung memberi hasil saat siap.

## Pasang di AI

Ganti `<domain-kiwi>` dan isi kredensial **kamu sendiri** (pakai akun Kiwi biasa, bukan `admin`; API key Zebrunner milik sendiri, username-nya sama dengan config MCP Zebrunner kamu).

Header yang dikirim:

| Header | Isi |
|---|---|
| `X-Kiwi-Username`, `X-Kiwi-Password` | akun Kiwi kamu |
| `X-Zebrunner-Username`, `X-Zebrunner-Api-Token` | sama seperti di config MCP Zebrunner |

### Claude Code (terminal)

```bash
claude mcp add --transport http -s user kaspin-kiwi https://<domain-kiwi>/mcp \
  --header "X-Kiwi-Username: <user>" --header "X-Kiwi-Password: <password>" \
  --header "X-Zebrunner-Username: <user zebrunner>" --header "X-Zebrunner-Api-Token: <token>"
```

### Claude Desktop (butuh Node.js, sama seperti config Zebrunner)

> **Jangan memakai format `"type": "http"` di sini.** Itu format Claude Code. `claude_desktop_config.json` tidak mendukung entri HTTP langsung, sehingga entrinya diam-diam diabaikan dan server tidak muncul. Claude Desktop harus lewat jembatan `mcp-remote`.

Salin nilai `command` dari entri `zebrunner` kamu yang sudah berjalan (supaya path `npx` ikut benar), lalu:

```json
"kaspin-kiwi": {
  "command": "<sama dengan command di entri zebrunner>",
  "args": [
    "-y", "mcp-remote@latest", "https://<domain-kiwi>/mcp",
    "--header", "X-Kiwi-Username:${KIWI_USERNAME}",
    "--header", "X-Kiwi-Password:${KIWI_PASSWORD}",
    "--header", "X-Zebrunner-Username:${ZEBRUNNER_USERNAME}",
    "--header", "X-Zebrunner-Api-Token:${ZEBRUNNER_API_TOKEN}"
  ],
  "env": {
    "KIWI_USERNAME": "<user>", "KIWI_PASSWORD": "<password>",
    "ZEBRUNNER_USERNAME": "<user zebrunner>", "ZEBRUNNER_API_TOKEN": "<token>"
  }
}
```

Bentuk `${...}` menjaga password tidak tampil di daftar proses. Kalau gagal, tulis nilainya langsung di `args` seperti entri Zebrunner (`X-Kiwi-Password:isinya`).

Setelah menyimpan: pastikan JSON valid (`python3 -c "import json,sys; json.load(open(sys.argv[1])); print('JSON valid')" "$HOME/Library/Application Support/Claude/claude_desktop_config.json"`), lalu **tutup total dengan Cmd+Q** dan buka lagi. Kalau tidak muncul, log ada di `~/Library/Logs/Claude/mcp-server-kaspin-kiwi.log` (hapus password/token sebelum membagikannya).

Claude Pro/Team juga bisa lewat Settings -> Connectors -> Custom Connector, mengisi URL dan keempat header.

### Codex CLI dan ChatGPT desktop (`~/.codex/config.toml`)

ChatGPT desktop memakai file yang sama dengan Codex CLI, jadi satu config cukup untuk keduanya. Server dipanggil dari laptop.

```toml
[mcp_servers.kaspin-kiwi]
url = "https://<domain-kiwi>/mcp"
tool_timeout_sec = 120
http_headers = { X-Kiwi-Username = "<user>", X-Kiwi-Password = "<password>", X-Zebrunner-Username = "<user zebrunner>", X-Zebrunner-Api-Token = "<token>" }

# Tool baca boleh langsung disetujui. Tool impor, create_test_case, create_test_case_csv, dan delete_test_case
# tetap perlu persetujuan manual: layar persetujuan menampilkan dry_run, jadi penulisan ke Kiwi tidak terjadi tanpa sepengetahuanmu.
[mcp_servers.kaspin-kiwi.tools.check_connection]
approval_mode = "approve"
[mcp_servers.kaspin-kiwi.tools.search_test_case]
approval_mode = "approve"
[mcp_servers.kaspin-kiwi.tools.get_import_status]
approval_mode = "approve"
[mcp_servers.kaspin-kiwi.tools.get_file_format]
approval_mode = "approve"
[mcp_servers.kaspin-kiwi.tools.get_create_format]
approval_mode = "approve"
```

`http_headers` menyimpan password dan token sebagai teks biasa, jadi batasi aksesnya: `chmod 600 ~/.codex/config.toml`. Aplikasi desktop macOS tidak membaca variabel lingkungan dari shell, sehingga `env_http_headers` (nilai header dari variabel lingkungan) hanya praktis untuk Codex CLI yang dijalankan dari terminal.

### GitHub Copilot (VS Code, `.vscode/mcp.json`) dan Gemini CLI

Belum diuji; format di bawah mengikuti dokumentasi umum masing-masing dan **perlu dicek**:

```json
{ "servers": { "kaspin-kiwi": { "type": "http", "url": "https://<domain-kiwi>/mcp",
    "headers": { "X-Kiwi-Username": "<user>", "X-Kiwi-Password": "<password>",
                 "X-Zebrunner-Username": "<user zebrunner>", "X-Zebrunner-Api-Token": "<token>" } } } }
```

Gemini CLI (`~/.gemini/settings.json`): kunci `mcpServers.kaspin-kiwi` dengan `httpUrl` dan `headers` yang sama.

### ChatGPT desktop

Lihat bagian Codex di atas: ChatGPT desktop dipasang lewat `~/.codex/config.toml` yang sama. Pratinjau impor terbukti berjalan dengan hasil identik dengan klien lain; penulisan (`dry_run=false`) lewat ChatGPT desktop belum diuji.

## Contoh prompt

**Sebut nama MCP-nya dan "Kiwi".** Kalau hanya menulis "dry run", sebagian AI mengira itu uji coba menjalankan test case dan memakai MCP Zebrunner (bahkan menawarkan membuat test run). Di sini "dry run" berarti pratinjau impor tanpa menulis.

> Pakai MCP kaspin-kiwi: pratinjau impor (dry run, tanpa menulis) test case dari https://<workspace>.zebrunner.com/projects/KPWEB2/test-cases?suiteId=1616 ke Kiwi.

> Pakai kaspin-kiwi: impor test case ini ke Kiwi: https://<workspace>.zebrunner.com/projects/KPPOS/test-cases?caseId=898 (pratinjau dulu)

> Pakai kaspin-kiwi: impor file test-cases.csv yang saya lampirkan ke product KPWEB2 (pratinjau dulu)

> Pakai kaspin-kiwi: buat test case login dari requirement ini di product KPWEB2 di Kiwi. Cari case yang sudah ada dulu, lalu tampilkan preview sebelum menulis; buat sebagai draft.

Untuk case baru, key boleh kosong; judul yang sudah ada di suite/plan yang sama (sesuai `suite_path`) dilewati. Isi `draft: false` hanya bila case siap menjadi CONFIRMED.

Cek laporan pratinjau (jumlah plan dan case, peringatan bila product akan dibuat), lalu minta AI melanjutkan dengan `dry_run=false`.

File yang dilampirkan di chat dibaca AI lalu dikirim sebagai data (`import_cases` / `import_csv_text`, maks 100 case per panggilan). File yang lebih besar dikirim bertahap; aman karena case yang sudah ada dilewati. Setelah batch terakhir, cocokkan jumlah dibuat + dilewati dengan jumlah baris file. Untuk file sangat besar, data yang melewati AI memakan banyak token dan bisa tersalin kurang tepat; gunakan mode lokal (`import_file`) atau, bila perlu, link upload (opsional, di bawah).

### Link upload (opsional, default mati, khusus backup/impor)

Server dapat menyediakan link upload sekali pakai (15 menit, maks 5 MB) untuk file besar, tanpa melewati AI. Fitur ini menambah satu URL publik, jadi **tidak aktif** kecuali `MCP_ENABLE_UPLOAD=1` di `mcp.env` server. Bila aktif, tersedia tool `create_upload_link()` dan `import_uploaded_file(upload_id, product, dry_run=true)`.

## Mengubah satu test case yang sudah ada

Panggil `get_test_case(product, case_id)` dahulu, lalu `update_test_case` dengan field yang ingin diubah. Product harus memiliki case tersebut. `dry_run=true` menampilkan nilai sebelum/sesudah tanpa menulis; lanjutkan dengan `dry_run=false` hanya setelah pengguna setuju. Jika nilainya sudah sama, tool melaporkan `No changes` tanpa menulis.

`title` dipangkas spasi tepinya, wajib berisi teks dan maksimal 255 karakter. `priority` menerima persis High, Medium, Low, Trivial, Not set, atau P1–P5 (High=P1, Medium/Not set=P3, Low=P4, Trivial=P5). `status` menerima nama yang tersedia di instance Kiwi tanpa membedakan huruf besar/kecil; DISABLED berarti soft delete jika tersedia. Judul yang sama dengan case lain pada plan yang sama menghasilkan peringatan, tetapi perubahan tetap diperbolehkan.

Field yang tidak dikirim atau bernilai `null` tidak berubah. `description`, `preconditions`, `postconditions` berisi `""` mengosongkan bagian tersebut. `steps` berisi daftar `{"action": "...", "expected": "..."}` mengganti seluruh step; `[]` mengosongkan semuanya. Teks format kaspin dapat diubah per bagian. Jika `get_test_case` menampilkan `text format: raw`, kirim **keempat** field description, preconditions, postconditions, steps sekaligus untuk mengganti seluruh teks, atau ubah hanya title/priority/status. Preview penggantian raw menampilkan teks lama (maksimal 1.500 karakter) dan teks baru.

Tool ini hanya mengubah satu case melalui `TestCase.update`; tidak membuat data, memindahkan category/plan, mengedit tag/automation/component/attachment, atau mengubah banyak case sekaligus.

> Pakai kaspin-kiwi: baca case #123 di product KPWEB2 dengan get_test_case, lalu tampilkan preview perubahan priority menjadi High dan description menjadi "Owner login memakai akun valid". Tulis hanya setelah saya setuju.

## Menonaktifkan atau menghapus satu test case

Panggil `delete_test_case(product, case_id)` untuk satu case di product pemiliknya. `dry_run=true` menampilkan pratinjau. Gunakan `dry_run=false` hanya setelah pengguna setuju. Secara default (`permanent=false`), status berubah menjadi DISABLED dan riwayat eksekusi tetap tersimpan. Pulihkan status sebelumnya dengan `update_test_case(status=...)`.

Gunakan `permanent=true` hanya atas permintaan eksplisit pengguna. Server harus mengaktifkan `MCP_ENABLE_DELETE` (`1`, `true`, atau `yes`). Case harus sudah berstatus DISABLED dengan `is_confirmed=false` dan tidak memiliki catatan eksekusi. Jika perlu, nonaktifkan case dulu dengan `permanent=false, dry_run=false`, lalu buat pratinjau penghapusan permanen dalam panggilan terpisah. Penghapusan permanen ikut menghapus tautan, properti, komentar, dan lampiran case, serta tidak bisa dibatalkan.

## Membuat test case baru dari file (CSV / Excel / Google Sheets)

Pakai [template CSV](examples/create-template.csv) atau [template Excel](examples/create-template.xlsx).
AI membaca lampiran/tab, lalu mengirim teks tabel melalui `create_test_case_csv`; **server tidak menerima file atau membuka link** pada jalur kreasi ini. Product Kiwi harus sudah ada. Panggil `get_create_format` dahulu; `get_file_format` khusus backup/impor.

| Kolom | Aturan |
|---|---|
| `suite_path` | Wajib di header dan baris pertama case; level dipisah ` > `. |
| `title` | Wajib di header; judul terisi memulai case baru. |
| `priority` | Opsional: High, Medium, Low, Trivial, Not set; kosong = Not set. |
| `draft` | Opsional: yes/no, true/false, y/n, 1/0; kosong = yes (PROPOSED), no = CONFIRMED. |
| `description` | Opsional: deskripsi. |
| `preconditions` | Opsional: kondisi awal. |
| `postconditions` | Opsional: kondisi akhir. |
| `action` | Opsional: aksi step. |
| `expected` | Opsional: hasil yang diharapkan. |

Satu baris per step. Baris lanjutan mengosongkan `title` dan kolom lain, hanya mengisi `action`/`expected`; baris kosong dilewati. Contoh:

```csv
suite_path,title,priority,draft,description,preconditions,postconditions,action,expected
Contoh > Login,Login berhasil,High,yes,,,,Buka login,Form tampil
,,,,,,,Isi akun valid dan klik Masuk,Dashboard tampil
Contoh > Login,Password salah,Medium,yes,,,,Isi password salah,Pesan error tampil
```

Header tetap: spasi tepi/BOM diabaikan, huruf besar/kecil disamakan, spasi/underscore/tanda hubung dinormalisasi menjadi `_`. Kolom kosong di kanan (atau bernama `Unnamed: n` dari pandas) yang seluruh selnya kosong diabaikan, tetapi kolom tanpa nama yang berisi nilai (mis. kolom nomor baris) ditolak. Kolom asing, kolom wajib hilang, atau nama kolom ganda ditolak. Tambahan gaya backup `key` dan `step_no` diterima; pada step lanjutan `key` harus kosong/sama dan `step_no` diabaikan. Nilai priority/draft tidak membedakan huruf besar/kecil, tetapi nilai lain ditolak. CSV boleh memakai `,`, `;` (umum pada Excel lokal Indonesia/Eropa), atau TAB; sel berisi pemisah/baris baru harus dikutip. Judul yang sudah ada di suite/plan yang sama dilewati. Maksimal 100 case per panggilan; bagi tabel besar menjadi beberapa batch.

- **CSV:** lampirkan file; AI mengirim teksnya tanpa mengubah isi.
- **Excel (.xlsx):** lampirkan file; AI membaca sheet pertama, mempertahankan header, nilai sel dan susunan baris, lalu mengirim CSV text tanpa meringkas, menggabung, menerjemahkan atau mengurutkan ulang. `.xls`/Numbers perlu diekspor ke `.xlsx` atau CSV dahulu.
- **Google Sheets:** AI memakai akses Google Drive/Sheets miliknya untuk membaca tab berisi case (`gid` pada link). Jika akses tidak tersedia, unduh tab sebagai CSV (File > Download > Comma-separated values) atau `.xlsx`, lalu lampirkan. Hanya jika sheet dibagikan sebagai **"anyone with the link"**, AI boleh mengambil URL ekspor CSV: `https://docs.google.com/spreadsheets/d/<id>/export?format=csv&gid=<tab id>`. Server sendiri tidak mengambil URL.

> Pakai kaspin-kiwi: buat test case baru dari lampiran Excel ini di product KPWEB2 di Kiwi. Baca get_create_format dan sheet pertama, kirim tabel sebagai CSV text, tampilkan preview dulu sebelum menulis.

> Pakai kaspin-kiwi: baca tab test case pada Google Sheets ini dengan akses Google kamu untuk membuat case baru di product KPWEB2 di Kiwi. Ikuti get_create_format; tampilkan preview dulu, lanjut menulis hanya setelah saya setuju.

## Format CSV / XLSX

Satu baris per step. Kolom:
`key, suite_path, title, priority, draft, description, preconditions, postconditions, step_no, action, expected`

- `suite_path`: level suite dipisah ` > `, mis. `Owner > Login > Login with Google`
- baris pertama tiap case membawa data case; baris berikutnya hanya `key`, `step_no`, `action`, `expected`
- `priority`: `High`, `Medium`, `Low`, `Trivial`, `Not set`; `draft`: `yes`/`no`
- `key` wajib dan unik
- contoh siap pakai: `mcp/examples/import-sample.csv` dan `import-sample.xlsx` (4 case, product `MCPTEST`)
- JSON: daftar objek case dengan field yang sama (`steps` berisi `{action, expected}`), atau bentuk lama `scripts/zebrunner_*_suite.json`

## Mode lokal (cadangan, tanpa server)

Server yang sama bisa jalan di laptop lewat stdio, mis. untuk uji atau jaringan tanpa akses ke server. Di mode ini kredensial dibaca dari variabel lingkungan (`KIWI_URL`, `KIWI_USERNAME`, `KIWI_PASSWORD`, `ZEBRUNNER_USERNAME`, `ZEBRUNNER_API_TOKEN`, opsional `ZEBRUNNER_URL`), dan tersedia dua tool tambahan yang membaca/menulis disk lokal: `import_file(path)` dan `zebrunner_backup(url, out_path)` (simpan ke `.json`/`.csv`/`.xlsx`). Kedua tool itu sengaja **tidak ada** di server hosting.

```bash
python3 -m venv ~/.kaspin-kiwi && ~/.kaspin-kiwi/bin/pip install ./mcp   # Python 3.10+
~/.kaspin-kiwi/bin/kaspin-kiwi-mcp --print-config                         # config siap tempel
```

## Pengembangan dan deploy

```bash
cd mcp && uv sync && uv run pytest            # atau: pip install -e . pytest && pytest
uv run kaspin-kiwi-mcp --http --port 8765      # mode hosting lokal; butuh KIWI_URL
```

Pemasangan di server (systemd, nginx, batas resource): lihat `deploy/server/README.md`.

## Status verifikasi

Terbukti di server nyata (`<domain-kiwi>`):
- koneksi lewat nginx + HTTPS, service systemd dengan batas resource, `restart kiwi` ikut me-restart MCP
- autentikasi Zebrunner (header) dan login Kiwi per pengguna
- baca (pratinjau) dan **tulis** ke Kiwi: plan bertingkat, kategori, case, tag; idempoten; job latar belakang untuk suite besar (109 case dalam sekitar 1,5 menit)
- pratinjau suite yang sama memberi hasil identik di Claude Code, Codex CLI, Claude Desktop, dan ChatGPT desktop

Tes otomatis memakai Kiwi RPC dan Zebrunner MCP tiruan, termasuk uji transport HTTP lokal.

**Belum** diuji:
- penulisan lewat Codex CLI, Claude Desktop, dan ChatGPT desktop (baru pratinjau)
- lampiran file di chat (`import_csv_text` / `import_cases` pada file nyata) dan jalur `.xlsx`
- akun Kiwi QA biasa (non-admin): izin yang dibutuhkan untuk membuat plan/kategori/case
- Copilot dan Gemini CLI
