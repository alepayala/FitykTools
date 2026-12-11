@echo off
rem Run a FitykTools batch fit from the command line (see fityk_batch.py).
rem   fityk_batch C:\data\raman
python "%~dp0fityk_batch.py" %*
