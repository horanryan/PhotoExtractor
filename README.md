# QC Photo Extractor

Watches a folder of QC inspection PDFs. When a new "Zero Defect" report
appears, it exports the images from its "Photo Documentation" pages into a
per-job folder (`<Customer> <Job#>`). Windows only.

## Setup

```
pip install -r requirements.txt
copy settings.example.json settings.local.json   # then edit the paths
```

`settings.local.json` is ignored by git. `--source`, `--photos`, `--state`, and
`--interval` can also be passed on the command line.

## Usage

```
python main.py                     # watch and export
python main.py --release-to-cloud  # also free OneDrive local copies afterwards
```

QC filenames must look like `<Customer>_<Job#>_QC.pdf`. On first run, existing
PDFs are recorded as already handled; only new files are processed. State and
logs are kept in `%LOCALAPPDATA%\pdf-photo-watcher` by default.
