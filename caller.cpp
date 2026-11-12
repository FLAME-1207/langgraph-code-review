#include <cstddef>
#include <cstring>
const char* load_label(bool custom);

std::size_t label_length(bool custom)
{
    const char* label = load_label(custom);
    return label ? std::strlen(label) : 0;
} // label_length：读取标签并计算长度。
