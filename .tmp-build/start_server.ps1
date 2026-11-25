# 独立拉起 esp-ai-server（供 Win32_Process 调用，避免被工具进程树回收）
Set-Location 'C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server'
& '.\.venv\Scripts\python.exe' 'src\main.py' 1>> 'C:\Users\23624\Desktop\esp32-xiaoming\.tmp-build\server_out.log' 2>> 'C:\Users\23624\Desktop\esp32-xiaoming\.tmp-build\server_err.log'
