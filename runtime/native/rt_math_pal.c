#include <math.h>

float kova_math_hypotf(float x, float y) {
#ifdef _WIN32
    return (float)_hypot((double)x, (double)y);
#else
    return (float)hypot((double)x, (double)y);
#endif
}
