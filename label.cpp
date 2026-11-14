const char* load_label(bool custom)
{
    if (custom) {
        return "custom";
    }
    return nullptr;
} // load_label：根据开关读取标签。
