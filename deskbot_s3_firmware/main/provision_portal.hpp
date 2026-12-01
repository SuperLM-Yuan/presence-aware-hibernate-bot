#pragma once

// 未配网时的手机配网页：DNS 把所有域名指到热点，80 端口给出填写 Wi-Fi 的网页。
typedef void (*PortalWifiCallback)(const char *ssid, const char *pass);

void portal_start(PortalWifiCallback on_wifi);
void portal_stop();
void portal_set_status(int wifi_state, const char *ip, const char *diag);
