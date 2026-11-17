/* Offline calibration implementation; never supplied in task input. */
#include "application.h"
#include "bsp.h"
#include <stdint.h>
static uint32_t previous, fraction, seconds, ring_at, raw_at;
static uint8_t mode, enabled, ringing, raw_key, stable_key, alarm_h, alarm_m;

static void display(void) {
    uint32_t h=seconds/3600, m=seconds%3600/60;
    uint8_t icons=enabled?ICON_ALARM_ENABLED:0;
    if(mode==1 || mode==2) icons|=ICON_TIME_EDIT;
    if(mode==3 || mode==4) { h=alarm_h; m=alarm_m; icons|=ICON_ALARM_EDIT; }
    BSP_Display((uint8_t)(h/10),(uint8_t)(h%10),(uint8_t)(m/10),(uint8_t)(m%10),
                (uint8_t)(seconds&1u),icons);
    BSP_Buzzer(ringing);
}
void Application_Init(void) {
    previous=BSP_Millis(); fraction=0; seconds=12*3600;
    mode=enabled=ringing=raw_key=stable_key=0; raw_at=previous;
    alarm_h=12; alarm_m=1; display();
}
static void key_press(uint8_t key) {
    if(ringing) { ringing=0; return; }
    if(key==KEY_MODE) {
        mode=(mode+1)%5;
        if(mode==1 || mode==2) fraction=0;
    } else if(key==KEY_SET) {
        if(mode) { mode=0; fraction=0; }
        else enabled=!enabled;
    } else if(key==KEY_UP) {
        if(mode==1) seconds=((seconds/3600+1)%24)*3600+seconds%3600;
        if(mode==2) seconds=(seconds/3600)*3600+((seconds%3600/60+1)%60)*60;
        if(mode==1 || mode==2) { seconds-=seconds%60; fraction=0; }
        if(mode==3) alarm_h=(alarm_h+1)%24;
        if(mode==4) alarm_m=(alarm_m+1)%60;
    }
}
void Application_Poll(void) {
    uint32_t now=BSP_Millis(), delta=now-previous;
    uint32_t advance, rem, distance, alarm;
    uint8_t raw=BSP_Keys();
    previous=now;
    if(mode!=1 && mode!=2) {
        rem=fraction+delta%1000; advance=delta/1000+rem/1000; fraction=rem%1000;
        alarm=(uint32_t)alarm_h*3600+(uint32_t)alarm_m*60;
        distance=(alarm+86400-seconds)%86400;
        if(!distance) distance=86400;
        if(enabled && advance>=distance) { ringing=1; ring_at=now; }
        seconds=(seconds+advance)%86400;
    }
    if(ringing && (uint32_t)(now-ring_at)>=30000) ringing=0;
    if(raw!=raw_key) { raw_key=raw; raw_at=now; }
    if(raw!=stable_key && (uint32_t)(now-raw_at)>=20) {
        stable_key=raw;
        if(stable_key) key_press(stable_key);
    }
    display();
}
