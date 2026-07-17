WScript.sleep 3000
Set objNetwork = CreateObject("WScript.Network")
objNetWork.MapNetworkDrive"M:","\\192.168.11.152\M-server"
objNetWork.MapNetworkDrive"L:","\\192.168.11.152\L-server"
objNetWork.MapNetworkDrive"V:","\\192.168.11.152\V-server"