#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <sys/time.h>
#include <time.h>
static long shift(void){static long s=-1; if(s==-1){const char*e=getenv("CLOCK_SHIFT"); s=e?atol(e):0;} return s;}
int clock_gettime(clockid_t c, struct timespec*t){static int(*f)(clockid_t,struct timespec*); if(!f)f=dlsym(RTLD_NEXT,"clock_gettime"); int r=f(c,t); if(!r&&(c==CLOCK_REALTIME||c==CLOCK_REALTIME_COARSE))t->tv_sec+=shift(); return r;}
int gettimeofday(struct timeval*t, void*z){struct timespec n; int r=clock_gettime(CLOCK_REALTIME,&n); if(t){t->tv_sec=n.tv_sec;t->tv_usec=n.tv_nsec/1000;} return r;}
time_t time(time_t*t){struct timespec n; clock_gettime(CLOCK_REALTIME,&n); if(t)*t=n.tv_sec; return n.tv_sec;}
