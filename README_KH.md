# XAUUSD Signal Desk: ការដំឡើង

**ចំណាំ:** កម្មវិធីនេះ​មិន​ដាក់​ order ​ទេ។ វា​បង្ហាញ​តែ BUY / SELL / WAIT ប៉ុណ្ណោះ។

## ជំហាន

1. ដំឡើង Python 3.10 ឬ​ខ្ពស់​ជាង។
2. ដំឡើង MetaTrader 5 ហើយ Login ចូល account របស់អ្នក។ ត្រូវ​ប្រាកដ​ថា XAUUSD ស្ថិត​ក្នុង Market Watch។
3. បើក Terminal (Command Prompt) នៅ​ក្នុង folder `xauusd_signal_desk` ហើយ​រត់៖
   ```
   pip install -r requirements.txt
   ```
4. បើ​ឈ្មោះ symbol របស់ broker ខុស (ឧ. `XAUUSD.m`) ឲ្យ​កែ `SYMBOL` នៅ​ក្នុង `app.py`។
5. រត់ server៖
   ```
   python app.py
   ```
6. បើក browser ហើយ​ចូល​ទៅ `http://127.0.0.1:5000`

## ចំណាំ

- MetaTrader5 Python package ដំណើរការ​បាន​លើ **Windows** ប៉ុណ្ណោះ។ ត្រូវ​ទុក MT5 ឲ្យ​បើក​ពេល​រត់ app។
- Signal ត្រូវ​បាន​គណនា​ម្ដង​ក្នុង​មួយ M1 candle ដែល​បិទ​រួច។
- Lots ត្រូវ​បាន​គណនា​ឲ្យ​ហានិភ័យ​ប្រហែល 1% នៃ equity។
- ទិន្នន័យ​ថ្ងៃ​ពេល​ជា server time របស់ broker។
