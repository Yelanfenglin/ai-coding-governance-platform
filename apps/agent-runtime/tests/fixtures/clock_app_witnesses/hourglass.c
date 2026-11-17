/* Offline calibration implementation; never supplied in task input. */
#include "application.h"
#include "bsp.h"
#include <stdint.h>
#include <string.h>
static uint32_t previous, elapsed, raw_at, key_at, done_at;
static uint8_t raw_orientation, stable_orientation, anchor;
static uint8_t active, paused, done, raw_key, stable_key;

static void start(uint8_t orientation) {
    anchor=orientation; active=1; paused=done=0; elapsed=0;
}
static void reset(void) { active=paused=done=0; elapsed=0; }
static void display(void) {
    uint8_t rows[8], i, bottom=(uint8_t)(16*elapsed/60000), index;
    memset(rows,0,sizeof(rows));
    for(i=0;i<16-bottom;i++) { index=i; rows[index/8]|=(uint8_t)(1u<<(index%8)); }
    for(i=0;i<bottom;i++) { index=(uint8_t)(32+i); rows[index/8]|=(uint8_t)(1u<<(index%8)); }
    BSP_Matrix(rows);
    BSP_Buzzer(done && (uint32_t)(BSP_Millis()-done_at)<3000);
}
void Application_Init(void) {
    previous=BSP_Millis(); raw_at=key_at=previous;
    raw_orientation=stable_orientation=BSP_Orientation();
    anchor=stable_orientation==ORIENT_FLAT?ORIENT_UP:stable_orientation;
    raw_key=stable_key=0; reset(); display();
}
void Application_Poll(void) {
    uint32_t now=BSP_Millis(), delta=now-previous;
    uint8_t orientation=BSP_Orientation(), key=BSP_Keys()&KEY_MODE;
    previous=now;
    if(active && !paused && !done) {
        if(delta>=60000-elapsed) { elapsed=60000; done=1; done_at=now; }
        else elapsed+=delta;
    }
    if(orientation!=raw_orientation) { raw_orientation=orientation; raw_at=now; }
    if(orientation!=stable_orientation && (uint32_t)(now-raw_at)>=30) {
        stable_orientation=orientation;
        if(orientation==ORIENT_FLAT) { if(active && !done) paused=1; }
        else if(orientation!=anchor) start(orientation);
        else if(active && !done) paused=0;
    }
    if(key!=raw_key) { raw_key=key; key_at=now; }
    if(key!=stable_key && (uint32_t)(now-key_at)>=20) {
        stable_key=key;
        if(key) reset();
    }
    display();
}
