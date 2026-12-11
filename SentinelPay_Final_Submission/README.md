# SentinelPay Final Submission

Academic documentation package for the existing SentinelPay Django project.
Prepared 2026-12-11 from repository source, tests and genuine local UI captures.

## Start here

- [Project report](Project_Report/SentinelPay_Project_Report.pdf) and editable DOCX.
- [Final presentation](Final_Presentation/SentinelPay_Final_Presentation.pptx).
- [Test case workbook](Test_Cases/SentinelPay_Test_Cases.xlsx) and PDF.
- [Test execution report](Test_Execution_Reports/Test_Execution_Report.pdf).
- [Database ERD (PNG)](UML_Diagrams/exported/09_erd.png), [SVG](UML_Diagrams/exported/09_erd.svg), and [PlantUML source](UML_Diagrams/source/09_erd.puml).
- [UI screenshot guide](Technical_Documentation/UI_Screenshot_Guide.md).
- [Editable UML source](UML_Diagrams/source/) and PNG/SVG exports.
- [Application CSV reports](Application_Reports/).
- [Demonstration guide](Technical_Documentation/README_and_Demo_Guide.md).

## Accuracy and verification

- `python manage.py check`: passed, 0 issues.
- `python -m pytest -v`: 117 passed, 0 failed (verified run: 238.77 seconds).
- The verified Python runtime was 3.12.10; this is not a 3.12.3 verification.
- SQLite is the default and automated-test backend. The existing project SQLite file was queried read-only; no reset or data modification was performed.
- MySQL 8.0 was not tested. No production/MySQL success is claimed.
- The screenshots and CSV examples use a separate isolated SQLite database and synthetic names/accounts.
- The fraud engine is deterministic and explainable, not machine-learning-based.
- No real bank, payment network or real funds are involved. Example account/IFSC values are illustrative simulation values.
- Bootstrap-style classes are locally styled; no Bootstrap package/CDN import was found.
- `requirements.txt` declares `mysqlclient==2.3.0`, while `requirements-mysql.txt` specifies `2.2.7`; resolve this before claiming a tested MySQL deployment.

## Folder map

| Folder | Contents |
|---|---|
| `Project_Report/` | Full project report in PDF and editable DOCX |
| `UML_Diagrams/` | PlantUML sources and PNG/SVG UML exports |
| `Architecture_Diagrams/` | Component, deployment, DFD, ERD and workflow exports |
| `Screenshots/` | Genuine application screen captures |
| `Test_Plans/` | Test plan in PDF and DOCX |
| `Test_Cases/` | Excel test cases and PDF |
| `Test_Procedures/` | Detailed execution procedures |
| `Test_Execution_Reports/` | Actual automated results and unexecuted items |
| `Application_Reports/` | Authenticated statement and analytics CSVs from synthetic data |
| `Technical_Documentation/` | SRS, architecture/modules, database design and demo/screen guides |
| `Final_Presentation/` | Academic presentation in PPTX format |

## Application demonstration

Use the existing project setup and a local development database. For safe demonstration, create a disposable SQLite database, configure temporary secrets through environment variables and use synthetic accounts only. Do not use production/MyBank credentials or real bank details. The package intentionally contains no demo password, SECRET_KEY, Fernet key or database credential.
