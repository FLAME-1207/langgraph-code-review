#include <cstddef>
#include <cstring>
const char* load_label(bool custom);

std::size_t label_length(bool custom)
{
    return std::strlen(load_label(custom));
} // label_length：读取标签并计算长度。
