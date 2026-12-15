// SPDX-License-Identifier: GPL-2.0
/*
 * legion_wmi_ext.c - Companion WMI/ACPI bridge for Lenovo Legion laptops
 *
 * Exposes Lenovo GameZone WMI, Lenovo Other Method WMI, and VPC2004 ACPI
 * controls not yet exposed by stock lenovo_wmi_* drivers, without relying on
 * DMI serial/product_name strings (safe on systems with corrupted/INVALID DMI).
 *
 * Coexists alongside lenovo_wmi_gamezone, lenovo_wmi_other, and ideapad_laptop.
 */

#include <linux/acpi.h>
#include <linux/init.h>
#include <linux/kernel.h>
#include <linux/kobject.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/sysfs.h>
#include <linux/wmi.h>

MODULE_AUTHOR("LegionCtl Project");
MODULE_DESCRIPTION("Companion Lenovo Legion WMI/ACPI Hardware Bridge");
MODULE_LICENSE("GPL");

#define LEGION_GAMEZONE_GUID	"887B54E3-DDDC-4B2C-8B88-68A26A8835D0"
#define LEGION_OTHER_GUID	"DC2A8805-3A8C-41BA-A6F7-092E0089CD3B"
#define LEGION_FAN_METHOD_GUID	"92549549-4BDE-4F06-AC04-CE8BF898DBAA"

/* LENOVO_GAMEZONE_DATA WMI Method IDs */
#define GZ_IS_SUPPORT_WINKEY	20
#define GZ_GET_WINKEY_STATUS	21
#define GZ_SET_WINKEY_STATUS	22
#define GZ_IS_SUPPORT_TP	23
#define GZ_GET_TP_STATUS	24
#define GZ_SET_TP_STATUS	25
#define GZ_IS_SUPPORT_GSYNC	40
#define GZ_GET_GSYNC_STATUS	41
#define GZ_SET_GSYNC_STATUS	42
#define GZ_IS_SUPPORT_OD	49
#define GZ_GET_OD_STATUS	50
#define GZ_SET_OD_STATUS	51
#define GZ_GET_SMARTFAN_MODE	45
#define GZ_IS_SUPPORT_IGPU	63
#define GZ_GET_IGPU_STATUS	64
#define GZ_SET_IGPU_STATUS	65

/* LENOVO_OTHER_METHOD WMI Method IDs */
#define OTHER_GET_FEATURE_VALUE	17
#define OTHER_SET_FEATURE_VALUE	18

/* LENOVO_OTHER_METHOD CapabilityIDs (from reverse-engineered Legion protocol) */
#define CAP_IGPU_MODE		0x00010000U
#define CAP_FLIP_TO_START	0x00030000U
#define CAP_OVERDRIVE		0x001A0000U
#define CAP_CPU_TEMP_LIMIT	0x0104FF00U
#define CAP_APU_SPPT_LIMIT	0x0105FF00U
#define CAP_CPU_CROSS_LOAD	0x0106FF00U
#define CAP_GPU_POWER_BOOST	0x0201FF00U
#define CAP_GPU_CTGP		0x0202FF00U
#define CAP_GPU_TEMP_LIMIT	0x0203FF00U
#define CAP_GPU_TO_CPU_BOOST	0x020BFF00U
#define CAP_FAN_FULL_SPEED	0x04020000U

/* VPC2004 ACPI Battery commands (SBMC / GBMD) */
#define VPC_SBMC_CONSERVATION_ON	0x03
#define VPC_SBMC_CONSERVATION_OFF	0x05
#define VPC_SBMC_RAPID_CHARGE_ON	0x07
#define VPC_SBMC_RAPID_CHARGE_OFF	0x08
#define VPC_GBMD_RAPID_CHARGE_BIT	BIT(2)
#define VPC_GBMD_CONSERVATION_BIT	BIT(5)

static DEFINE_MUTEX(legion_wmi_lock);
static struct kobject *legion_kobj;
static acpi_handle vpc_handle;
static u32 raw_feature_id = CAP_FAN_FULL_SPEED;

struct wmi_args_1u32 {
	u32 arg0;
} __packed;

struct wmi_args_2u32 {
	u32 arg0;
	u32 arg1;
} __packed;

static int eval_wmi_u32(const char *guid, u32 method_id,
			const void *in_buf, size_t in_len, u32 *out_val)
{
	struct acpi_buffer input = {
		.length = in_buf ? in_len : 0,
		.pointer = (void *)in_buf,
	};
	struct acpi_buffer output = { ACPI_ALLOCATE_BUFFER, NULL };
	union acpi_object *obj;
	acpi_status status;
	int ret = 0;

	if (!wmi_has_guid(guid))
		return -ENODEV;

	mutex_lock(&legion_wmi_lock);
	status = wmi_evaluate_method(guid, 0, method_id, &input, &output);
	mutex_unlock(&legion_wmi_lock);

	if (ACPI_FAILURE(status))
		return -EIO;

	obj = output.pointer;
	if (!obj) {
		if (out_val)
			*out_val = 0;
		return 0;
	}

	if (obj->type == ACPI_TYPE_INTEGER) {
		if (out_val)
			*out_val = (u32)obj->integer.value;
	} else if (obj->type == ACPI_TYPE_BUFFER && obj->buffer.length >= 4) {
		if (out_val)
			*out_val = *(u32 *)obj->buffer.pointer;
	} else if (out_val) {
		ret = -EINVAL;
	}

	kfree(obj);
	return ret;
}

static int gz_get(u32 method_id, u32 *val)
{
	return eval_wmi_u32(LEGION_GAMEZONE_GUID, method_id, NULL, 0, val);
}

static int gz_set(u32 method_id, u32 val)
{
	struct wmi_args_1u32 args = { .arg0 = val };
	u32 out = 0;

	return eval_wmi_u32(LEGION_GAMEZONE_GUID, method_id, &args, sizeof(args), &out);
}

static u32 resolve_cap_id(u32 cap_id, bool for_write)
{
	u32 mode = 0;

	if ((cap_id & 0x0000FF00U) != 0x0000FF00U)
		return cap_id;

	if (for_write)
		return cap_id;

	if (gz_get(GZ_GET_SMARTFAN_MODE, &mode) == 0 && mode != 0)
		return (cap_id & 0xFFFF00FFU) | ((mode & 0xFFU) << 8);

	return cap_id;
}

static int other_get_feature(u32 cap_id, u32 *val)
{
	struct wmi_args_2u32 args = {
		.arg0 = resolve_cap_id(cap_id, false),
		.arg1 = 0,
	};

	return eval_wmi_u32(LEGION_OTHER_GUID, OTHER_GET_FEATURE_VALUE,
			    &args, sizeof(args), val);
}

static int other_set_feature(u32 cap_id, u32 val)
{
	struct wmi_args_2u32 args = {
		.arg0 = resolve_cap_id(cap_id, true),
		.arg1 = val,
	};
	u32 out = 0;

	return eval_wmi_u32(LEGION_OTHER_GUID, OTHER_SET_FEATURE_VALUE,
			    &args, sizeof(args), &out);
}

static acpi_status find_vpc_cb(acpi_handle handle, u32 lvl, void *ctx, void **rv)
{
	vpc_handle = handle;
	return AE_CTRL_TERMINATE;
}

static int vpc_get_gbmd(u64 *out_val)
{
	acpi_status status;

	if (!vpc_handle)
		return -ENODEV;

	mutex_lock(&legion_wmi_lock);
	status = acpi_evaluate_integer(vpc_handle, "GBMD", NULL, out_val);
	mutex_unlock(&legion_wmi_lock);

	return ACPI_FAILURE(status) ? -EIO : 0;
}

static int vpc_call_sbmc(u64 cmd)
{
	union acpi_object arg = {
		.type = ACPI_TYPE_INTEGER,
		.integer.value = cmd,
	};
	struct acpi_object_list params = {
		.count = 1,
		.pointer = &arg,
	};
	acpi_status status;

	if (!vpc_handle)
		return -ENODEV;

	mutex_lock(&legion_wmi_lock);
	status = acpi_evaluate_object(vpc_handle, "SBMC", &params, NULL);
	mutex_unlock(&legion_wmi_lock);

	return ACPI_FAILURE(status) ? -EIO : 0;
}

/* Helper macro for simple LENOVO_OTHER_METHOD CapabilityID attributes */
#define DEFINE_OTHER_CAP_ATTR(_name, _cap_id, _min, _max)			\
static ssize_t _name##_show(struct kobject *kobj, struct kobj_attribute *attr,	\
			    char *buf)						\
{										\
	u32 val = 0;								\
	int ret = other_get_feature(_cap_id, &val);				\
	if (ret)								\
		return ret;							\
	return sysfs_emit(buf, "%u\n", val);					\
}										\
static ssize_t _name##_store(struct kobject *kobj, struct kobj_attribute *attr,	\
			     const char *buf, size_t count)			\
{										\
	u32 val;								\
	int ret;								\
	if (kstrtou32(buf, 0, &val))						\
		return -EINVAL;							\
	if (val < (_min) || val > (_max))					\
		return -ERANGE;							\
	ret = other_set_feature(_cap_id, val);					\
	return ret ? ret : count;						\
}										\
static struct kobj_attribute attr_##_name = __ATTR_RW(_name)

DEFINE_OTHER_CAP_ATTR(fan_full_speed, CAP_FAN_FULL_SPEED, 0, 1);
DEFINE_OTHER_CAP_ATTR(flip_to_start, CAP_FLIP_TO_START, 0, 1);
DEFINE_OTHER_CAP_ATTR(cpu_temp_limit, CAP_CPU_TEMP_LIMIT, 60, 105);
DEFINE_OTHER_CAP_ATTR(apu_sppt_limit, CAP_APU_SPPT_LIMIT, 10, 200);
DEFINE_OTHER_CAP_ATTR(cpu_cross_load, CAP_CPU_CROSS_LOAD, 10, 200);
DEFINE_OTHER_CAP_ATTR(gpu_power_boost, CAP_GPU_POWER_BOOST, 0, 50);
DEFINE_OTHER_CAP_ATTR(gpu_ctgp, CAP_GPU_CTGP, 35, 175);
DEFINE_OTHER_CAP_ATTR(gpu_temp_limit, CAP_GPU_TEMP_LIMIT, 65, 95);
DEFINE_OTHER_CAP_ATTR(gpu_to_cpu_boost, CAP_GPU_TO_CPU_BOOST, 0, 50);

/* GameZone attributes: gsync_status, igpu_mode, overdrive, win_key_lock, touchpad_lock */
#define DEFINE_GZ_ATTR(_name, _get_id, _set_id, _min, _max)			\
static ssize_t _name##_show(struct kobject *kobj, struct kobj_attribute *attr,	\
			    char *buf)						\
{										\
	u32 val = 0;								\
	int ret = gz_get(_get_id, &val);					\
	if (ret)								\
		return ret;							\
	return sysfs_emit(buf, "%u\n", val);					\
}										\
static ssize_t _name##_store(struct kobject *kobj, struct kobj_attribute *attr,	\
			     const char *buf, size_t count)			\
{										\
	u32 val;								\
	int ret;								\
	if (kstrtou32(buf, 0, &val))						\
		return -EINVAL;							\
	if (val < (_min) || val > (_max))					\
		return -ERANGE;							\
	ret = gz_set(_set_id, val);						\
	return ret ? ret : count;						\
}										\
static struct kobj_attribute attr_##_name = __ATTR_RW(_name)

DEFINE_GZ_ATTR(gsync_status, GZ_GET_GSYNC_STATUS, GZ_SET_GSYNC_STATUS, 0, 1);
DEFINE_GZ_ATTR(win_key_lock, GZ_GET_WINKEY_STATUS, GZ_SET_WINKEY_STATUS, 0, 1);
DEFINE_GZ_ATTR(touchpad_lock, GZ_GET_TP_STATUS, GZ_SET_TP_STATUS, 0, 1);

/* iGPU Mode: try GameZone if supported, fall back to LENOVO_OTHER_METHOD CAP_IGPU_MODE */
static ssize_t igpu_mode_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 sup = 0, val = 0;
	int ret;

	if (gz_get(GZ_IS_SUPPORT_IGPU, &sup) == 0 && sup) {
		ret = gz_get(GZ_GET_IGPU_STATUS, &val);
		if (ret == 0)
			return sysfs_emit(buf, "%u\n", val);
	}
	ret = other_get_feature(CAP_IGPU_MODE, &val);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t igpu_mode_store(struct kobject *kobj, struct kobj_attribute *attr,
			       const char *buf, size_t count)
{
	u32 sup = 0, val;
	int ret;

	if (kstrtou32(buf, 0, &val) || val > 2)
		return -EINVAL;

	if (gz_get(GZ_IS_SUPPORT_IGPU, &sup) == 0 && sup) {
		ret = gz_set(GZ_SET_IGPU_STATUS, val);
		if (ret == 0)
			return count;
	}
	ret = other_set_feature(CAP_IGPU_MODE, val);
	return ret ? ret : count;
}
static struct kobj_attribute attr_igpu_mode = __ATTR_RW(igpu_mode);

/* Panel Overdrive: try GameZone first, fall back to LENOVO_OTHER_METHOD CAP_OVERDRIVE */
static ssize_t overdrive_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 sup = 0, val = 0;
	int ret;

	if (gz_get(GZ_IS_SUPPORT_OD, &sup) == 0 && sup) {
		ret = gz_get(GZ_GET_OD_STATUS, &val);
		if (ret == 0)
			return sysfs_emit(buf, "%u\n", val);
	}
	ret = other_get_feature(CAP_OVERDRIVE, &val);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t overdrive_store(struct kobject *kobj, struct kobj_attribute *attr,
			       const char *buf, size_t count)
{
	u32 sup = 0, val;
	int ret;

	if (kstrtou32(buf, 0, &val) || val > 1)
		return -EINVAL;

	if (gz_get(GZ_IS_SUPPORT_OD, &sup) == 0 && sup) {
		ret = gz_set(GZ_SET_OD_STATUS, val);
		if (ret == 0)
			return count;
	}
	ret = other_set_feature(CAP_OVERDRIVE, val);
	return ret ? ret : count;
}
static struct kobj_attribute attr_overdrive = __ATTR_RW(overdrive);

/* Rapid Charge via VPC2004 ACPI GBMD / SBMC */
static ssize_t rapid_charge_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u64 gbmd = 0;
	int ret = vpc_get_gbmd(&gbmd);

	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", (gbmd & VPC_GBMD_RAPID_CHARGE_BIT) ? 1 : 0);
}

static ssize_t rapid_charge_store(struct kobject *kobj, struct kobj_attribute *attr,
				  const char *buf, size_t count)
{
	u32 val;
	int ret;

	if (kstrtou32(buf, 0, &val) || val > 1)
		return -EINVAL;

	if (val == 1) {
		/* Lenovo firmware requires conservation mode off before rapid charge on */
		vpc_call_sbmc(VPC_SBMC_CONSERVATION_OFF);
		ret = vpc_call_sbmc(VPC_SBMC_RAPID_CHARGE_ON);
	} else {
		ret = vpc_call_sbmc(VPC_SBMC_RAPID_CHARGE_OFF);
	}
	return ret ? ret : count;
}
static struct kobj_attribute attr_rapid_charge = __ATTR_RW(rapid_charge);

/* Generic WMI Feature ID probe/writer for LENOVO_OTHER_METHOD */
static ssize_t feature_id_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "0x%08x\n", raw_feature_id);
}

static ssize_t feature_id_store(struct kobject *kobj, struct kobj_attribute *attr,
				const char *buf, size_t count)
{
	u32 val;

	if (kstrtou32(buf, 0, &val))
		return -EINVAL;
	raw_feature_id = val;
	return count;
}
static struct kobj_attribute attr_feature_id = __ATTR_RW(feature_id);

static ssize_t feature_value_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 val = 0;
	int ret = other_get_feature(raw_feature_id, &val);

	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t feature_value_store(struct kobject *kobj, struct kobj_attribute *attr,
				   const char *buf, size_t count)
{
	u32 val;
	int ret;

	if (kstrtou32(buf, 0, &val))
		return -EINVAL;
	ret = other_set_feature(raw_feature_id, val);
	return ret ? ret : count;
}
static struct kobj_attribute attr_feature_value = __ATTR_RW(feature_value);

/* Capabilities summary */
static ssize_t capabilities_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 sup_gsync = 0, sup_igpu = 0, sup_od = 0, sup_wk = 0, sup_tp = 0;

	gz_get(GZ_IS_SUPPORT_GSYNC, &sup_gsync);
	gz_get(GZ_IS_SUPPORT_IGPU, &sup_igpu);
	gz_get(GZ_IS_SUPPORT_OD, &sup_od);
	gz_get(GZ_IS_SUPPORT_WINKEY, &sup_wk);
	gz_get(GZ_IS_SUPPORT_TP, &sup_tp);

	return sysfs_emit(buf,
		"gamezone_guid=%d\n"
		"other_guid=%d\n"
		"fan_method_guid=%d\n"
		"vpc_acpi=%d\n"
		"support_gsync=%u\n"
		"support_igpu=%u\n"
		"support_overdrive=%u\n"
		"support_winkey=%u\n"
		"support_touchpad=%u\n",
		wmi_has_guid(LEGION_GAMEZONE_GUID) ? 1 : 0,
		wmi_has_guid(LEGION_OTHER_GUID) ? 1 : 0,
		wmi_has_guid(LEGION_FAN_METHOD_GUID) ? 1 : 0,
		vpc_handle ? 1 : 0,
		sup_gsync, sup_igpu, sup_od, sup_wk, sup_tp);
}
static struct kobj_attribute attr_capabilities = __ATTR_RO(capabilities);

static struct attribute *legion_attrs[] = {
	&attr_capabilities.attr,
	&attr_fan_full_speed.attr,
	&attr_overdrive.attr,
	&attr_gsync_status.attr,
	&attr_igpu_mode.attr,
	&attr_rapid_charge.attr,
	&attr_flip_to_start.attr,
	&attr_win_key_lock.attr,
	&attr_touchpad_lock.attr,
	&attr_cpu_temp_limit.attr,
	&attr_apu_sppt_limit.attr,
	&attr_cpu_cross_load.attr,
	&attr_gpu_power_boost.attr,
	&attr_gpu_ctgp.attr,
	&attr_gpu_temp_limit.attr,
	&attr_gpu_to_cpu_boost.attr,
	&attr_feature_id.attr,
	&attr_feature_value.attr,
	NULL,
};

static const struct attribute_group legion_attr_group = {
	.attrs = legion_attrs,
};

static int __init legion_wmi_ext_init(void)
{
	int ret;

	acpi_get_devices("VPC2004", find_vpc_cb, NULL, NULL);

	legion_kobj = kobject_create_and_add("legion_wmi_ext", kernel_kobj);
	if (!legion_kobj)
		return -ENOMEM;

	ret = sysfs_create_group(legion_kobj, &legion_attr_group);
	if (ret) {
		kobject_put(legion_kobj);
		return ret;
	}

	pr_info("legion_wmi_ext: loaded (gamezone=%d other=%d vpc=%d)\n",
		wmi_has_guid(LEGION_GAMEZONE_GUID),
		wmi_has_guid(LEGION_OTHER_GUID),
		vpc_handle != NULL);
	return 0;
}

static void __exit legion_wmi_ext_exit(void)
{
	sysfs_remove_group(legion_kobj, &legion_attr_group);
	kobject_put(legion_kobj);
	pr_info("legion_wmi_ext: unloaded\n");
}

module_init(legion_wmi_ext_init);
module_exit(legion_wmi_ext_exit);
