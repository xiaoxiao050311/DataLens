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


## UCI Bank Marketing (representative sample)

- Original dataset: **Bank Marketing**
- Author: S. Moro, P. Rita, P. Cortez
- Publisher: UCI Machine Learning Repository
- Official page: https://archive.ics.uci.edu/dataset/222/bank+marketing
- DOI: https://doi.org/10.24432/C5K306
- License: Creative Commons Attribution 4.0 International (CC BY 4.0)
- Upstream file: `bank-full.csv` (45,211 rows × 17 columns; semicolon-delimited)
- Mirror used to retrieve the original CSV: https://github.com/raederhans/ca6003-bank-marketing/blob/main/data/raw/bank-full.csv

`uci_bank_marketing_sample.csv` contains 200 original records selected from five separated ranges of the upstream file (source data lines 2–41, 9001–9040, 18001–18040, 27001–27040, and 45001–45040). The original header, quoting, semicolon delimiter and field values are preserved.

This fixture exercises semicolon detection, quoted categorical fields, mixed integer/text columns, large-row source characteristics and a schema unrelated to the product's prior e-commerce fixture. It is test-only and is not a built-in product dataset.

Attribution: Moro, S., Rita, P., & Cortez, P. (2014). *Bank Marketing* [Dataset]. UCI Machine Learning Repository. https://doi.org/10.24432/C5K306. Licensed under CC BY 4.0.

## UCI Wine Quality — White Wine

- Original dataset: **Wine Quality**
- Authors: P. Cortez, A. Cerdeira, F. Almeida, T. Matos, J. Reis
- Publisher: UCI Machine Learning Repository
- Official page: https://archive.ics.uci.edu/dataset/186/wine+quality
- DOI: https://doi.org/10.24432/C56S3T
- License: Creative Commons Attribution 4.0 International (CC BY 4.0)
- Upstream file: `winequality-white.csv` (4,898 rows × 12 columns; semicolon-delimited)
- Mirror used to retrieve the original CSV: https://github.com/casildata/wine-quality-multivariate-analysis/blob/main/data/raw/winequality-white.csv

`uci_winequality_white.csv` preserves the complete 4,898-row upstream file, including the quoted header and semicolon delimiter. It exercises a numeric-heavy scientific dataset with a different field vocabulary and no missing values.

Attribution: Cortez, P., Cerdeira, A., Almeida, F., Matos, T., & Reis, J. (2009). *Wine Quality* [Dataset]. UCI Machine Learning Repository. https://doi.org/10.24432/C56S3T. Licensed under CC BY 4.0.

## Palmer Penguins

- Original dataset: **Palmer Archipelago (Antarctica) Penguin Data**
- Data collector: Dr. Kristen Gorman; dataset package maintained by Allison Horst and contributors
- Publisher: Palmer Station LTER / `palmerpenguins`
- Project page: https://allisonhorst.github.io/palmerpenguins/
- Source repository: https://github.com/allisonhorst/palmerpenguins
- License: CC0 1.0
- Upstream file: `penguins.csv` (344 rows × 8 columns)

`palmer_penguins.csv` preserves the complete upstream file, including its literal `NA` missing-value tokens. This fixture checks that numeric columns with numeric values plus standard missing markers can be typed as numeric with SQL NULLs, while categorical `NA` tokens remain literal text unless the user explicitly configures their meaning. This avoids silently converting potentially valid category codes such as `NA` (Namibia) into NULL.

This fixture is test-only and is not a built-in product dataset.

Attribution: Horst, A. M., Hill, A. P., & Gorman, K. B. (2020). *Palmer Archipelago (Antarctica) Penguin Data*. CC0 1.0.
