#pragma once

// 未配网时的手机配网页：标准 DNS 劫持（兼容 EDNS0）+ 80 端口配网页面。
typedef void (*PortalWifiCallback)(const char *ssid, const char *pass);

void portal_start(PortalWifiCallback on_wifi);
void portal_stop();
void portal_set_status(int wifi_state, const char *ip, const char *diag);
void portal_set_scan_cache(const char *json);
