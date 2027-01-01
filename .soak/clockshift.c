// Linux: shift wall-clock time by the seconds (double) in $SOAK_CLOCK_FILE. Raw calls, so nothing recurses.
#define _GNU_SOURCE
#include <time.h>
#include <sys/time.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdlib.h>
#include <fcntl.h>
#include <unistd.h>
#include <dlfcn.h>
#include <sys/mman.h>
#include <sys/syscall.h>
static volatile double zero=0; static volatile double *off=0;
static double offset(void){ if(!off){ const char*p=getenv("SOAK_CLOCK_FILE"); volatile double*m=&zero;
  if(p){int fd=open(p,O_RDONLY); if(fd>=0){void*a=mmap(0,8,PROT_READ,MAP_SHARED,fd,0); if(a!=MAP_FAILED)m=a; close(fd);}} off=m;} return *off; }
static void add(struct timespec*t,double s){ long long n=(long long)(s*1e9)+t->tv_nsec; long long c=n/1000000000LL; n-=c*1000000000LL; if(n<0){n+=1000000000LL;c--;} t->tv_sec+=c; t->tv_nsec=n; }
int clock_gettime(clockid_t c, struct timespec*t){ int r=syscall(SYS_clock_gettime,c,t); if(!r&&(c==CLOCK_REALTIME||c==CLOCK_REALTIME_COARSE)) add(t,offset()); return r; }
int gettimeofday(struct timeval*restrict tv, void*restrict z){ struct timespec t; if(tv){ clock_gettime(CLOCK_REALTIME,&t); tv->tv_sec=t.tv_sec; tv->tv_usec=t.tv_nsec/1000;} return 0; }
time_t time(time_t*o){ struct timespec t; clock_gettime(CLOCK_REALTIME,&t); if(o)*o=t.tv_sec; return t.tv_sec; }
// A deadline far beyond the machine's uptime is a wall-clock one: give the kernel its own time back.
int pthread_cond_timedwait(pthread_cond_t*restrict c, pthread_mutex_t*restrict m, const struct timespec*restrict a){
  static int(*f)(pthread_cond_t*,pthread_mutex_t*,const struct timespec*)=0; if(!f) f=dlvsym(RTLD_NEXT,"pthread_cond_timedwait","GLIBC_2.3.2");
  struct timespec t=*a; if(t.tv_sec>1000000000) add(&t,-offset()); return f(c,m,&t); }
int sem_timedwait(sem_t*restrict s, const struct timespec*restrict a){
  static int(*f)(sem_t*,const struct timespec*)=0; if(!f) f=dlsym(RTLD_NEXT,"sem_timedwait");
  struct timespec t=*a; if(t.tv_sec>1000000000) add(&t,-offset()); return f(s,&t); }
