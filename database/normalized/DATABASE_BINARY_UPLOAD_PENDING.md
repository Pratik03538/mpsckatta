# SQLite binary upload pending

The normalized database was successfully generated and locally validated, but this GitHub connector's write interface only accepts UTF-8 text blobs. It cannot transfer the SQLite binary in this commit.

- Expected path: `database/normalized/mpsc_question_bank_final.db`
- Size: `31,821,824` bytes
- SHA-256: `b53197032fc1c2d4d32ea706124656caec0da388094dcda6fdeac5382c95df66`

After downloading the database artifact from the conversation, place it at the expected path and verify it before committing:

PowerShell:

```powershell
New-Item -ItemType Directory -Force .\database\normalized | Out-Null
Copy-Item "$HOME\Downloads\mpsc_question_bank_final.db" .\database\normalized\mpsc_question_bank_final.db
(Get-FileHash .\database\normalized\mpsc_question_bank_final.db -Algorithm SHA256).Hash.ToLower()
```

The resulting hash must exactly match the SHA-256 above. Then, from the repository checkout:

```powershell
git switch feature/mpsc-normalized-database
git add database/normalized/mpsc_question_bank_final.db
git commit -m "Add normalized MPSC SQLite database"
git push origin feature/mpsc-normalized-database
```

Do not amend, force-push, or modify `main` or `feature/his-001-topic-setup`. This branch is based on `feature/his-001-topic-setup` and is intended to hold the database deliverable only.
