name: Update Taiwan Stock Screener Data

on:
  schedule:
    # 台灣時間 (UTC+8) 週一至週五 17:45 自動執行
    - cron: '45 9 * * 1-5'
  workflow_dispatch: # 允許在 GitHub Actions 頁面手動點擊執行

permissions:
  contents: write

jobs:
  build-and-update:
    runs-on: ubuntu-latest

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'

      - name: Install dependencies
        run: |
          python -m pip install --upgrade pip
          pip install -r requirements.txt

      - name: Fetch TWSE/TPEx stock data and calculate indicators
        run: python scripts/fetch_and_calc.py

      - name: Commit and push updated data
        run: |
          git config --local user.email "github-actions[bot]@users.noreply.github.com"
          git config --local user.name "github-actions[bot]"
          git add data/
          if git diff --staged --quiet; then
            echo "今日無資料變動（非交易日或已更新），略過提交。"
          else
            git commit -m "chore: update stock data $(TZ='Asia/Taipei' date +'%Y-%m-%d %H:%M')"
            git push
          fi
