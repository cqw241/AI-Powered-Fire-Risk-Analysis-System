"""Vocabulary shared by the single-pass prompt, JSON Schema and evidence checks."""

# Visible prerequisites, independent of the legal conditions stored in risk packs.
# The prompt and the checker use the same vocabulary.
PREREQUISITES = {
    "ELECTRICAL_WIRING_VISIBLE_DAMAGE": ("电线", "物理损伤"),
    "WIRING_ENTRY_DAMAGE_OR_PROTECTION_MISSING": ("线缆出入口", "损伤或缺防护"),
    "ELECTRICAL_OVERHEAT_VISIBLE_SIGNS": ("电气连接点", "热损伤"),
    "POWER_STRIP_DAISY_CHAIN": ("插线板", "直接级联"),
    "TEMPORARY_WIRING_VISIBLE_HAZARD": ("临时线路", "危险敷设"),
    "ELECTRICAL_WIRING_VISIBLE_HAZARD": ("固定线路", "危险敷设"),
    "DISTRIBUTION_BOX_OPEN_OR_DAMAGED": ("配电箱", "开启或破损"),
    "COMBUSTIBLE_NEAR_ELECTRICAL_EQUIPMENT": ("电气设备", "紧邻可燃物"),
    "ELECTRICAL_EQUIPMENT_NEAR_WATER": ("电气设备", "接近水源"),
    "EV_BATTERY_INDOOR_CHARGING_CONCERN": ("电动自行车或电池", "室内充电"),
    "PASSAGE_OBSTRUCTED": ("人员通道", "受阻"),
    "EXIT_AREA_BLOCKED": ("出口", "受阻"),
    "EXIT_DOOR_LOCKED_VISIBLE": ("出口门", "物理锁闭"),
    "FIRE_LANE_OBSTRUCTION_CONCERN": ("车辆通道", "受阻"),
    "ESCAPE_RESCUE_OBSTACLE_PRESENT": ("救援开口", "固定障碍"),
    "EVACUATION_SIGN_OBSCURED": ("疏散指示标志", "遮挡"),
    "EVACUATION_SIGN_VISIBLE_DEFECT": ("疏散指示标志", "异常"),
    "EMERGENCY_LIGHT_VISIBLE_DEFECT": ("应急照明", "异常"),
    "FIRE_DOOR_HELD_OPEN": ("防火门", "被阻止关闭"),
    "FIRE_SHUTTER_OBSTRUCTED": ("防火卷帘", "受阻"),
    "HYDRANT_OBSTRUCTED": ("消火栓", "遮挡"),
    "EXTINGUISHER_OBSTRUCTED": ("灭火器", "遮挡"),
    "EXTINGUISHER_VISIBLE_DEFECT": ("灭火器", "异常"),
    "EXTINGUISHER_LOCATION_EMPTY": ("灭火器指定位置", "空置"),
    "FIRE_FACILITY_OBSCURED": ("其他消防设施", "遮挡"),
    "FIRE_FACILITY_DAMAGED_OR_DISABLED": ("消防设施", "损坏或停用"),
    "OPEN_FLAME_VISIBLE": ("明火或热作业", "可见"),
    "SMOKING_VISIBLE": ("吸烟行为", "可见"),
    "STORAGE_SLEEPING_COEXISTENCE": ("仓储区", "兼有寝具"),
    "MIXED_USE_SLEEPING_CONCERN": ("生产储存经营区", "兼有居住迹象"),
    "HAZARDOUS_MATERIAL_STORAGE_CONCERN": ("疑似危险品", "存放风险"),
    "SPRINKLER_OBSTRUCTED": ("喷头", "遮挡"),
    "FIRE_FACILITY_MARKING_OBSCURED_OR_DEFECTIVE": ("消防设施标识", "遮挡或缺损"),
}

SUBJECTS = sorted({"其他", *(p[0] for p in PREREQUISITES.values())})
CONDITIONS = sorted({"其他", *(p[1] for p in PREREQUISITES.values())})
