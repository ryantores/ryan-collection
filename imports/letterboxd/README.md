# Letterboxd export

Your full film history comes from three files in Letterboxd's data export.

1. On letterboxd.com: Settings → Data → Export your data. Unzip the download.
2. Upload ONLY these three files to this folder (Add file → Upload files):
   - `watched.csv`
   - `ratings.csv`
   - `diary.csv`

Do not upload the whole zip or any other file from it: `profile.csv` contains your
email address, and this repository is public.

Re-upload the three files now and then to refresh your full history. New diary entries
also arrive on their own from your Letterboxd RSS feed between uploads.

To choose your own Top 10 instead of using your highest ratings, list the titles
in `site/data/manual.json` under `films` → `top10`.
