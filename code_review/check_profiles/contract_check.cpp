#include <cstddef>
#include <cstdio>
#include <cstdlib>

std::size_t label_length(bool custom);
const char* load_label(bool custom);
extern "C" std::size_t __real_strlen(const char* value);

extern "C" std::size_t __wrap_strlen(const char* value)
{
    if (value == nullptr) {
        std::fputs("label_length(false) passed nullptr to strlen\n", stderr);
        std::exit(EXIT_FAILURE);
    }
    return __real_strlen(value);
} // __wrap_strlen：在测试中拦截传给 strlen 的空指针，并明确报错退出。

int main()
{
    if (label_length(true) != 6) {
        std::fputs("custom label must have length 6\n", stderr);
        return EXIT_FAILURE;
    }
    if (load_label(false) != nullptr) {
        std::fputs("load_label(false) must return nullptr\n", stderr);
        return EXIT_FAILURE;
    }
    if (label_length(false) != 0) {
        std::fputs("missing label must have length 0\n", stderr);
        return EXIT_FAILURE;
    }
    std::puts("contract checks passed");
    return EXIT_SUCCESS;
} // main：验证标签长度、缺省返回值约定及调用方的空值处理。
