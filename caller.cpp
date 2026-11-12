#include <cstddef>
#include <cstring>
const char* load_label(bool custom);

std::size_t label_length(bool custom)
{
    const char* label = load_label(custom);
    if (label == nullptr) {
        return 0;
    }
    return std::strlen(label);
} // label_length：读取标签并计算长度。
