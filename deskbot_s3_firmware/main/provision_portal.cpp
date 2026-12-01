#include "provision_portal.hpp"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_wifi.h"
#include "lwip/sockets.h"

static PortalWifiCallback s_on_wifi = nullptr;
static SemaphoreHandle_t s_mu = nullptr;
static volatile bool s_run = false;
static volatile int s_dns_alive = 0;
static volatile int s_http_alive = 0;
static int s_dns_fd = -1;
static int s_http_fd = -1;

static int s_wst = 0;
static char s_ip[24] = "";
static char s_diag[96] = "";

// 热点默认地址。DHCP 会把本机宣告成 DNS，手机解析任何域名都会来问这里。
static const uint8_t AP_IP[4] = {192, 168, 4, 1};

static const char PAGE[] =
    "<!doctype html><html lang=\"zh\"><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    "<title>DeskBot 配网</title>"
    "<style>body{font-family:sans-serif;background:#10141c;color:#e8eef8;margin:0;padding:24px}"
    "h1{font-size:22px}label{display:block;margin:14px 0 6px}input,button{width:100%;box-sizing:border-box;"
    "font-size:16px;padding:12px}button{margin-top:16px;background:#38d9ff;border:0;border-radius:8px}"
    ".net{display:block;width:100%;margin-top:8px;background:#1c2433;color:#e8eef8;text-align:left;border-radius:8px}"
    "#st{margin-top:16px;line-height:1.5;font-size:18px}</style>"
    "<h1>给 DeskBot 配网</h1>"
    "<p>选择下面搜到的 2.4GHz 网络，或自己填写。不要选机器人自己的热点。</p>"
    "<form method=\"POST\" action=\"/wifi\">"
    "<label>Wi-Fi 名称</label><input id=\"ssid\" name=\"ssid\" maxlength=\"32\" required autocomplete=\"off\">"
    "<label>密码（没有密码就留空）</label><input name=\"pass\" maxlength=\"64\" type=\"password\" autocomplete=\"off\">"
    "<button type=\"submit\">连接这个网络</button></form>"
    "<p id=\"nets\">正在搜索附近的网络…</p><p id=\"st\"></p>"
    "<script>let done=false;"
    "async function poll(){if(done)return;try{const j=await(await fetch('/status')).json();"
    "const el=document.getElementById('st');"
    "if(j.wst==2){done=true;el.style.color='#7dffb2';"
    "el.textContent='已连上 '+(j.ip||'')+'。可以关闭此页，配网热点马上会消失。';}"
    "else if(j.wst==3){el.style.color='#ffb020';el.textContent=j.msg||'没连上';}"
    "else if(j.msg){el.style.color='#e8eef8';el.textContent=j.msg;}"
    "}catch(e){}}"
    "async function loadNets(){const box=document.getElementById('nets');"
    "try{const list=await(await fetch('/scan')).json();box.innerHTML='';"
    "if(!list.length){box.textContent='附近没有搜到别的网络，请手动填写。';return;}"
    "for(const n of list){const b=document.createElement('button');b.type='button';b.className='net';"
    "b.textContent=n.s+'   '+n.r+' dBm';"
    "b.onclick=function(){document.getElementById('ssid').value=n.s;};box.appendChild(b);}}"
    "catch(e){box.textContent='搜索失败，请手动填写。';}}"
    "poll();setInterval(poll,1000);loadNets();</script>";

static void url_decode(char *s) {
    char *r = s;
    char *w = s;
    while (*r) {
        if (*r == '+') {
            *w++ = ' ';
            r++;
        } else if (*r == '%' && isxdigit((unsigned char)r[1]) && isxdigit((unsigned char)r[2])) {
            char hex[3] = {r[1], r[2], 0};
            *w++ = (char)strtol(hex, nullptr, 16);
            r += 3;
        } else {
            *w++ = *r++;
        }
    }
    *w = '\0';
}

static void form_get(const char *body, const char *key, char *out, int out_len) {
    out[0] = '\0';
    if (!body || !key || out_len <= 0) return;
    int klen = (int)strlen(key);
    const char *p = body;
    while (*p) {
        if (strncmp(p, key, klen) == 0 && p[klen] == '=') {
            p += klen + 1;
            int i = 0;
            while (*p && *p != '&' && i < out_len - 1) out[i++] = *p++;
            out[i] = '\0';
            url_decode(out);
            return;
        }
        while (*p && *p != '&') p++;
        if (*p == '&') p++;
    }
}

static void http_send(int fd, const char *status, const char *type, const char *body) {
    char hdr[192];
    int blen = (int)strlen(body);
    int n = snprintf(hdr, sizeof(hdr),
                     "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
                     "Connection: close\r\nCache-Control: no-store\r\n\r\n",
                     status, type, blen);
    if (n > 0) send(fd, hdr, n, 0);
    if (blen > 0) send(fd, body, blen, 0);
}

static void json_escape(const uint8_t *src, char *out, int out_len) {
    int j = 0;
    for (int i = 0; src[i] && j < out_len - 1; ++i) {
        unsigned char c = src[i];
        if (c < 0x20 || c == '"' || c == '\\') continue;
        out[j++] = (char)c;
    }
    out[j] = '\0';
}

static void build_scan_json(char *out, int out_len) {
    snprintf(out, out_len, "[]");
    wifi_scan_config_t cfg = {};
    if (esp_wifi_scan_start(&cfg, true) != ESP_OK) return;

    static wifi_ap_record_t rec[12];
    uint16_t n = 12;
    if (esp_wifi_scan_get_ap_records(&n, rec) != ESP_OK) {
        esp_wifi_clear_ap_list();
        return;
    }
    esp_wifi_clear_ap_list();

    int used = snprintf(out, out_len, "[");
    int added = 0;
    for (int i = 0; i < (int)n && added < 8 && used < out_len - 48; ++i) {
        if (rec[i].ssid[0] == '\0') continue;
        if (strncmp((const char *)rec[i].ssid, "DeskBot-S3", 10) == 0) continue;
        bool dup = false;
        for (int k = 0; k < i; ++k) {
            if (strcmp((const char *)rec[k].ssid, (const char *)rec[i].ssid) == 0) {
                dup = true;
                break;
            }
        }
        if (dup) continue;
        char name[33];
        json_escape(rec[i].ssid, name, sizeof(name));
        if (name[0] == '\0') continue;
        int wr = snprintf(out + used, out_len - used, "%s{\"s\":\"%s\",\"r\":%d}",
                          added ? "," : "", name, (int)rec[i].rssi);
        if (wr < 0 || used + wr >= out_len) break;
        used += wr;
        added++;
    }
    snprintf(out + used, out_len - used, "]");
}

static void copy_status(int *wst, char *ip, int ip_len, char *diag, int diag_len) {
    if (s_mu) xSemaphoreTake(s_mu, portMAX_DELAY);
    if (wst) *wst = s_wst;
    snprintf(ip, ip_len, "%s", s_ip);
    snprintf(diag, diag_len, "%s", s_diag);
    if (s_mu) xSemaphoreGive(s_mu);
}

static void handle_client(int fd) {
    static char req[1280];
    int got = 0;
    struct timeval tv = {};
    tv.tv_sec = 2;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    while (got < (int)sizeof(req) - 1) {
        int n = recv(fd, req + got, sizeof(req) - 1 - got, 0);
        if (n <= 0) break;
        got += n;
        req[got] = '\0';
        char *hdr_end = strstr(req, "\r\n\r\n");
        if (!hdr_end) continue;
        int header_len = (int)(hdr_end + 4 - req);
        int content_len = 0;
        const char *cl = strstr(req, "Content-Length:");
        if (!cl) cl = strstr(req, "content-length:");
        if (cl) content_len = atoi(cl + 15);
        if (content_len < 0) content_len = 0;
        if (content_len > 400) content_len = 400;
        if (got >= header_len + content_len) break;
    }
    if (got <= 0) return;
    req[got] = '\0';

    bool post = (strncmp(req, "POST ", 5) == 0);
    char *body = strstr(req, "\r\n\r\n");
    if (body) body += 4;
    else body = req + got;

    if (post && strstr(req, "POST /wifi")) {
        char ssid[33];
        char pass[65];
        form_get(body, "ssid", ssid, sizeof(ssid));
        form_get(body, "pass", pass, sizeof(pass));
        if (ssid[0] == '\0') {
            http_send(fd, "400 Bad Request", "text/plain; charset=utf-8", "ssid empty");
            return;
        }
        if (s_on_wifi) s_on_wifi(ssid, pass);
        http_send(fd, "200 OK", "text/html; charset=utf-8", PAGE);
        return;
    }

    if (strncmp(req, "GET /scan", 9) == 0) {
        static char scan_json[640];
        build_scan_json(scan_json, sizeof(scan_json));
        http_send(fd, "200 OK", "application/json; charset=utf-8", scan_json);
        return;
    }

    if (strncmp(req, "GET /status", 11) == 0) {
        int wst = 0;
        char ip[24];
        char diag[96];
        char json[220];
        copy_status(&wst, ip, sizeof(ip), diag, sizeof(diag));
        snprintf(json, sizeof(json), "{\"wst\":%d,\"ip\":\"%s\",\"msg\":\"%s\"}", wst, ip, diag);
        http_send(fd, "200 OK", "application/json; charset=utf-8", json);
        return;
    }

    http_send(fd, "200 OK", "text/html; charset=utf-8", PAGE);
}

static int dns_reply(const uint8_t *req, int req_len, uint8_t *out, int out_max) {
    if (req_len < 12 || req_len > 256 || out_max < req_len + 16) return -1;
    if (req[2] & 0x80) return -1; // 不是查询
    memcpy(out, req, req_len);
    out[2] = 0x84;
    out[3] = 0x00;
    out[6] = 0x00;
    out[7] = 0x01;
    int n = req_len;
    out[n++] = 0xC0;
    out[n++] = 0x0C;
    out[n++] = 0x00;
    out[n++] = 0x01;
    out[n++] = 0x00;
    out[n++] = 0x01;
    out[n++] = 0x00;
    out[n++] = 0x00;
    out[n++] = 0x00;
    out[n++] = 0x1E;
    out[n++] = 0x00;
    out[n++] = 0x04;
    memcpy(out + n, AP_IP, 4);
    n += 4;
    return n;
}

static void dns_task(void *arg) {
    (void)arg;
    s_dns_alive = 1;
    int fd = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (fd < 0) {
        s_dns_alive = 0;
        vTaskDelete(nullptr);
        return;
    }
    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(53);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        s_dns_alive = 0;
        vTaskDelete(nullptr);
        return;
    }
    struct timeval tv = {};
    tv.tv_sec = 0;
    tv.tv_usec = 400000;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    s_dns_fd = fd;

    uint8_t req[300];
    uint8_t resp[320];
    while (s_run) {
        struct sockaddr_in src = {};
        socklen_t slen = sizeof(src);
        int n = recvfrom(fd, req, sizeof(req), 0, (struct sockaddr *)&src, &slen);
        if (n <= 0) continue;
        int rn = dns_reply(req, n, resp, sizeof(resp));
        if (rn > 0) sendto(fd, resp, rn, 0, (struct sockaddr *)&src, slen);
    }
    s_dns_fd = -1;
    close(fd);
    s_dns_alive = 0;
    vTaskDelete(nullptr);
}

static void http_task(void *arg) {
    (void)arg;
    s_http_alive = 1;
    int fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (fd < 0) {
        s_http_alive = 0;
        vTaskDelete(nullptr);
        return;
    }
    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(80);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(fd, 2) != 0) {
        close(fd);
        s_http_alive = 0;
        vTaskDelete(nullptr);
        return;
    }
    s_http_fd = fd;
    while (s_run) {
        fd_set rfds;
        FD_ZERO(&rfds);
        FD_SET(fd, &rfds);
        struct timeval tv = {};
        tv.tv_sec = 0;
        tv.tv_usec = 400000;
        int sel = select(fd + 1, &rfds, nullptr, nullptr, &tv);
        if (sel <= 0 || !s_run) continue;
        int c = accept(fd, nullptr, nullptr);
        if (c < 0) continue;
        handle_client(c);
        close(c);
    }
    s_http_fd = -1;
    close(fd);
    s_http_alive = 0;
    vTaskDelete(nullptr);
}

void portal_set_status(int wifi_state, const char *ip, const char *diag) {
    if (!s_mu) return;
    xSemaphoreTake(s_mu, portMAX_DELAY);
    s_wst = wifi_state;
    snprintf(s_ip, sizeof(s_ip), "%s", ip ? ip : "");
    snprintf(s_diag, sizeof(s_diag), "%s", diag ? diag : "");
    for (char *p = s_diag; *p; ++p) {
        if (*p == '"' || *p == '\\') *p = '\'';
    }
    xSemaphoreGive(s_mu);
}

void portal_start(PortalWifiCallback on_wifi) {
    if (s_run) return;
    s_on_wifi = on_wifi;
    if (!s_mu) s_mu = xSemaphoreCreateMutex();
    s_run = true;
    xTaskCreate(dns_task, "prov_dns", 3072, nullptr, 4, nullptr);
    xTaskCreate(http_task, "prov_http", 8192, nullptr, 4, nullptr);
}

void portal_stop() {
    if (!s_run && !s_dns_alive && !s_http_alive) return;
    s_run = false;
    if (s_dns_fd >= 0) shutdown(s_dns_fd, SHUT_RDWR);
    if (s_http_fd >= 0) shutdown(s_http_fd, SHUT_RDWR);
    for (int i = 0; i < 40 && (s_dns_alive || s_http_alive); ++i) {
        vTaskDelay(pdMS_TO_TICKS(50));
    }
}
