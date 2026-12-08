# Test fixture attribution

## UCI Bike Sharing

- Original dataset: **Bike Sharing**
- Author: Hadi Fanaee-T
- Publisher: UCI Machine Learning Repository
- Official page: https://archive.ics.uci.edu/dataset/275/bike+sharing+dataset
- DOI: https://doi.org/10.24432/C5W894
- License: Creative Commons Attribution 4.0 International (CC BY 4.0)
- Upstream file: `hour.csv`
- Mirror used to retrieve the source CSV: https://github.com/WillKoehrsen/probabilistic-programming/tree/master/data/bike-sharing

`uci_bike_sharing_hour_sample.csv` contains 80 original hourly observations selected from four separated ranges of the upstream `hour.csv` file (source lines 2–21, 5001–5020, 10001–10020, and 17001–17020). The header and values are preserved; no values were transformed.

This small fixture is used only for automated tests of non-e-commerce schemas, date/dimension/measure inference, source isolation, and query-workbench behavior. It is not a new built-in demo dataset and is not intended for statistical conclusions.

Attribution: Fanaee-T, H. (2013). *Bike Sharing* [Dataset]. UCI Machine Learning Repository. https://doi.org/10.24432/C5W894. Licensed under CC BY 4.0.


## Synthetic SQL workbench fixture

- File: `ecommerce.py`
- Purpose: deterministic synthetic data used only by isolated browser and SQLite lifecycle tests.
- Scope: generated into each test's temporary directory and registered through the same explicit SourceStore import path as any user-owned database.
- Runtime: never imported by `src/sql_agent`, never registered as a product data source, and never selected by the application.
