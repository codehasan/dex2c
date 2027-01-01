#!/usr/bin/env python
# coding=utf-8
import argparse
import os
import re
import sys
import json
import io
import zipfile

from os import path
from logging import getLogger, INFO
from androguard.core import androconf
from androguard.core.analysis import analysis
from androguard.core.androconf import show_logging
from androguard.core.bytecodes import apk, dvm
from androguard.util import read
from dex2c.compiler import Dex2C
from dex2c.util import (
    JniLongName,
    get_method_triple,
    get_access_method,
    is_synthetic_method,
    is_native_method,
)
from subprocess import check_call, PIPE, STDOUT, run, CalledProcessError
from random import choice
from string import ascii_letters, digits
from shutil import copy, move, make_archive, rmtree, copytree


current_dir = os.path.dirname(os.path.abspath(__file__))
tools_dir = os.path.join(current_dir, "tools")

APKTOOL = os.path.join(tools_dir, "apktool.jar")
APKTOOL2 = os.path.join(tools_dir, "apktool.bat")
APKTOOL3 = os.path.join(tools_dir, "apktool")
SIGNJAR = os.path.join(tools_dir, "apksigner.jar")
MANIFEST_EDITOR = os.path.join(tools_dir, "manifest-editor.jar")
NDKBUILD = "ndk-build"

SKIP_SYNTHETIC_METHODS = False
IGNORE_APP_LIB_ABIS = False
Logger = getLogger("dcc")


def is_windows():
    return os.name == "nt"


def cpu_count():
    num_processes = os.cpu_count()
    if num_processes is None:
        num_processes = 2
    return num_processes


# n
def create_tmp_directory():
    Logger.info("Creating .tmp folder")
    if not path.exists(".tmp"):
        os.mkdir(".tmp")


# n
def get_random_str(length=8):
    characters = ascii_letters + digits
    result = "".join(choice(characters) for i in range(length))
    return result


# n
def make_temp_dir(prefix="dcc"):
    random_str = get_random_str()
    tmp = path.join(".tmp", prefix + random_str)

    while path.exists(tmp) and path.isdir(tmp):
        random_str = get_random_str()
        tmp = path.join(".tmp", prefix + random_str)
    os.mkdir(tmp)
    tmp = os.path.normpath(tmp)

    return tmp


# n
def make_temp_file(suffix=""):
    random_str = get_random_str()
    tmp = path.join(".tmp", random_str + suffix)

    while path.exists(tmp) and path.isfile(tmp):
        random_str = get_random_str()
        tmp = path.join(".tmp", random_str + suffix)
    open(tmp, "w")

    return tmp


def modify_application_name(manifest_path, custom_loader):
    from xml.etree import ElementTree as ET

    ns = "http://schemas.android.com/apk/res/android"
    ET.register_namespace("android", ns)

    with open(manifest_path, "r") as f:
        file_contents = f.read()

    manifest_start = file_contents.index("<manifest")
    before_manifest = file_contents[:manifest_start]

    root = ET.fromstring(file_contents[manifest_start:])

    application = root.find("application")
    if f"{{{ns}}}name" in application.attrib:
        application.attrib[f"{{{ns}}}name"] = custom_loader
    else:
        application.set(f"{{{ns}}}name", custom_loader)

    if f"{{{ns}}}extractNativeLibs" in application.attrib:
        application.attrib[f"{{{ns}}}extractNativeLibs"] = "true"

    xml_str = ET.tostring(root, encoding="utf-8").decode()
    output = before_manifest + xml_str

    with open(manifest_path, "w") as f:
        f.write(output)


# n
def clean_tmp_directory():
    tmpdir = ".tmp"
    try:
        Logger.info("Removing .tmp folder")
        rmtree(tmpdir)
    except OSError:
        run(["rd", "/s", "/q", tmpdir], shell=True)


class ApkTool(object):
    dcc_cfg = {}
    with open("dcc.cfg") as fp:
        dcc_cfg = json.load(fp)

    APKTOOL = dcc_cfg["apktool"]

    @staticmethod
    def decompile(apk):
        outdir = make_temp_dir("dcc-apktool-")
        if is_windows():
            check_call([APKTOOL2, "d", "-resm", "keep", "-f", "-o", outdir, apk])
        else:
            check_call(["bash", APKTOOL3, "d", "-r", "-f", "-o", outdir, apk])
        return outdir

    @staticmethod
    def compile(decompiled_dir):
        unsiged_apk = make_temp_file("-unsigned.apk")
        if is_windows():
            check_call(
                [APKTOOL2, "b", "-o", unsiged_apk, decompiled_dir],
                stderr=STDOUT,
            )
        else:
            check_call(
                [
                    "bash",
                    APKTOOL3,
                    "b",
                    "-o",
                    unsiged_apk,
                    decompiled_dir,
                ],
                stderr=STDOUT,
            )
        return unsiged_apk


# n
def change_min_sdk(command=list(), min_sdk="21", update_existing=True):
    if "--min-sdk-version" in command:
        if update_existing:
            min_sdk_value_index = command.index("--min-sdk-version") + 1
            command[min_sdk_value_index] = min_sdk
        else:
            return
    else:
        command.append("--min-sdk-version")
        command.append(min_sdk)


# n
def change_max_sdk(command=list(), max_sdk="33", update_existing=True):
    if "--max-sdk-version" in command:
        if update_existing:
            max_sdk_value_index = command.index("--max-sdk-version") + 1
            command[max_sdk_value_index] = max_sdk
        else:
            return
    else:
        command.append("--max-sdk-version")
        command.append(max_sdk)


# n
def zipalign(input_apk, output_apk):
    Logger.info(f"Zipaligning {input_apk} -> {output_apk}")
    command = ["zipalign"]

    def _new_zipalign():
        try:
            result = run(command, input="", stderr=PIPE, text=True)
            return "-P <pagesize_kb>" in result.stderr
        except (CalledProcessError, FileNotFoundError):
            return False

    if _new_zipalign():
        Logger.info("Using latest zipalign (-P 16)")
        command.extend(["-P", "16", "-f", "4"])
    else:
        Logger.info("Using legacy zipalign (-p)")
        command.extend(["-p", "-f", "4"])

    command.extend([input_apk, output_apk])

    try:
        check_call(command, stderr=STDOUT)
    except Exception as ex:
        Logger.error("Zipaligning %s failed!" % input_apk, exc_info=True)
        print(f"{str(ex)}")


def sign(unsigned_apk, signed_apk):
    signature = {}
    keystore = ""

    Logger.info(f"Signing {unsigned_apk} -> {signed_apk}")

    with open("dcc.cfg") as fp:
        dcc_cfg = json.load(fp)
        signature = dcc_cfg["signature"]
        keystore = signature["keystore_path"]

    if (
        signature["v1_enabled"] is False
        and signature["v2_enabled"] is False
        and signature["v3_enabled"] is False
    ):
        Logger.warning("At least one signing scheme should be enabled from v1, v2 & v3")
        move_unsigned(unsigned_apk, signed_apk)
        return

    if not path.exists(keystore) or not path.isfile(keystore):
        Logger.error("KeyStore not found in defined path or not recognized as a file")
        move_unsigned(unsigned_apk, signed_apk)
        return

    command = [
        "java",
        "-jar",
        SIGNJAR,
        "sign",
        "--in",
        unsigned_apk,
        "--out",
        signed_apk,
        "--ks",
        keystore,
        "--ks-key-alias",
        signature["alias"],
        "--ks-pass",
        "pass:" + signature["keystore_pass"],
        "--key-pass",
        "pass:" + signature["store_pass"],
    ]

    command.append("--v1-signing-enabled")
    command.append("true" if signature["v1_enabled"] is True else "false")
    command.append("--v2-signing-enabled")
    command.append("true" if signature["v2_enabled"] is True else "false")
    command.append("--v3-signing-enabled")
    command.append("true" if signature["v3_enabled"] is True else "false")
    command.append("--v4-signing-enabled")
    command.append("false")

    if signature["v1_enabled"] is True:
        change_min_sdk(command, "21")
        change_max_sdk(command, "23")
        command.append("--v1-signer-name")
        command.append("ANDROID")

    if signature["v2_enabled"] is True:
        change_min_sdk(command, "24", False)
        change_max_sdk(command, "26")

    if signature["v3_enabled"] is True:
        change_min_sdk(command, "28", False)
        change_max_sdk(command, "29")

    try:
        check_call(command, stderr=STDOUT)
    except Exception as ex:
        Logger.error("Signing %s failed!" % unsigned_apk, exc_info=True)
        print(f"{str(ex)}")
        move_unsigned(unsigned_apk, signed_apk)


def move_unsigned(unsigned_apk, signed_apk):
    Logger.info("Moving unsigned apk -> " + signed_apk)
    copy(unsigned_apk, signed_apk)


def build_project(project_dir):
    _cmd = [NDKBUILD, "-C", project_dir]
    try:
        cmd = _cmd + ["-j%d" % cpu_count()]
        check_call(cmd, stderr=STDOUT)
    except CalledProcessError:
        Logger.warning("Parallel build failed, retrying serial build...")
        check_call(_cmd, stderr=STDOUT)


def auto_vm(filename):
    ret = androconf.is_android(filename)
    dex_files = list()

    if ret == "APK":
        for dex in apk.APK(filename).get_all_dex():
            dex_files.append(dvm.DalvikVMFormat(dex))

    elif ret == "DEX" or ret == "DEY":
        dex_files.append(dvm.DalvikVMFormat(read(filename)))

    else:
        raise Exception("Unsupported file %s" % filename)

    return dex_files


class MethodFilter(object):
    def __init__(self, rules, vm):
        self._compile_filters = []
        self._keep_filters = []
        self._compile_full_match = set()

        self.conflict_methods = set()
        self.native_methods = set()
        self.annotated_methods = set()

        self._load_filter_rules(rules)
        self._init_conflict_methods(vm)
        self._init_native_methods(vm)
        self._init_annotation_methods(vm)

    def _load_filter_rules(self, rules):
        for line in rules:
            line = line.strip()
            if line[0] == "!":
                line = line[1:].strip()
                self._keep_filters.append(re.compile(line))
            elif line[0] == "=":
                line = line[1:].strip()
                self._compile_full_match.add(line)
            else:
                self._compile_filters.append(re.compile(line))

    def _init_conflict_methods(self, vm):
        all_methods = {}
        for m in vm.get_methods():
            method_triple = get_method_triple(m, return_type=False)
            if method_triple in all_methods:
                self.conflict_methods.add(m)
                self.conflict_methods.add(all_methods[method_triple])
            else:
                all_methods[method_triple] = m

    def _init_native_methods(self, vm):
        for m in vm.get_methods():
            cls_name, name, _ = get_method_triple(m)

            access = get_access_method(m.get_access_flags())
            if "native" in access:
                self.native_methods.add((cls_name, name))

    def _add_annotation_method(self, method):
        if not is_synthetic_method(method) and not is_native_method(method):
            self.annotated_methods.add(method)

    def _init_annotation_methods(self, vm):
        for c in vm.get_classes():
            adi_off = c.get_annotations_off()
            if adi_off == 0:
                continue

            adi = vm.CM.get_obj_by_offset(adi_off)
            annotated_class = False
            # ref:https://github.com/androguard/androguard/issues/175
            if adi.get_class_annotations_off() != 0:
                ann_set_item = vm.CM.get_obj_by_offset(adi.get_class_annotations_off())
                for aoffitem in ann_set_item.get_annotation_off_item():
                    annotation_item = vm.CM.get_obj_by_offset(
                        aoffitem.get_annotation_off()
                    )
                    encoded_annotation = annotation_item.get_annotation()
                    type_desc = vm.CM.get_type(encoded_annotation.get_type_idx())
                    if type_desc.endswith("Dex2C;"):
                        annotated_class = True
                        for method in c.get_methods():
                            self._add_annotation_method(method)
                        break

            if not annotated_class:
                for mi in adi.get_method_annotations():
                    method = vm.get_method_by_idx(mi.get_method_idx())
                    ann_set_item = vm.CM.get_obj_by_offset(mi.get_annotations_off())

                    for aoffitem in ann_set_item.get_annotation_off_item():
                        annotation_item = vm.CM.get_obj_by_offset(
                            aoffitem.get_annotation_off()
                        )
                        encoded_annotation = annotation_item.get_annotation()
                        type_desc = vm.CM.get_type(encoded_annotation.get_type_idx())
                        if type_desc.endswith("Dex2C;"):
                            self._add_annotation_method(method)

    def should_compile(self, method):
        # don't compile functions that have same parameter but differ return type
        if method in self.conflict_methods:
            return False

        # synthetic method
        if is_synthetic_method(method) and SKIP_SYNTHETIC_METHODS:
            return False

        # native method
        if is_native_method(method):
            return False

        method_triple = get_method_triple(method)
        cls_name, name, _ = method_triple

        # Skip static constructor
        if name == "<clinit>":
            return False

        # Android VM may find the wrong method using short jni name
        # don't compile function if there is a same named native method
        if (cls_name, name) in self.native_methods:
            return False

        full_name = "".join(method_triple)
        for rule in self._keep_filters:
            if rule.search(full_name):
                return False

        if full_name in self._compile_full_match:
            return True

        if method in self.annotated_methods:
            return True

        for rule in self._compile_filters:
            if rule.search(full_name):
                return True

        return False


def copy_compiled_libs(project_dir, decompiled_dir, lib_dir):
    compiled_libs_dir = path.join(project_dir, "libs")
    decompiled_libs_dir = path.join(decompiled_dir, lib_dir)
    is_unkown_dir = lib_dir != "lib"
    unknown_files = []

    if is_unkown_dir:
        if not path.exists(decompiled_libs_dir):
            decompiled_libs_dir = path.join(decompiled_dir, "unknown", lib_dir)

    if not path.exists(compiled_libs_dir):
        return

    android_mk_filename = path.join(project_dir, "jni", "Android.mk")
    local_module_value = ""
    with open(android_mk_filename, "r") as android_mk_file:
        for line in android_mk_file:
            if line.startswith("LOCAL_MODULE"):
                _, local_module_value = line.split(":=", 1)
                local_module_value = local_module_value.strip()
                break

    if not local_module_value:
        raise Exception(f"LOCAL_MODULE not found in {android_mk_filename}")

    lib_filename = "lib" + local_module_value + ".so"

    if not path.exists(decompiled_libs_dir):
        copytree(compiled_libs_dir, decompiled_libs_dir)

        if is_unkown_dir:
            for abi in os.listdir(decompiled_libs_dir):
                abi_path = path.join(decompiled_libs_dir, abi)
                if path.isdir(abi_path):
                    for lib_file in os.listdir(abi_path):
                        relative_path = path.join(lib_dir, abi, lib_file)
                        unknown_files.append(relative_path)
            update_apktool_yml(decompiled_dir, unknown_files)
        return

    valid_abis = {
        "armeabi", "armeabi-v7a", "arm64-v8a",
        "x86", "x86_64", "mips", "mips64"
    }

    for abi in os.listdir(compiled_libs_dir):
        src_abi_dir = path.join(compiled_libs_dir, abi)

        if not path.isdir(src_abi_dir) or abi not in valid_abis:
            continue

        src_lib = path.join(src_abi_dir, lib_filename)
        if not path.exists(src_lib):
            continue

        dst_abi_dir = path.join(decompiled_libs_dir, abi)

        if not path.exists(dst_abi_dir) and abi == "armeabi":
            armeabi_v7a_dir = path.join(decompiled_libs_dir, "armeabi-v7a")
            if path.exists(armeabi_v7a_dir):
                Logger.warning("Use armeabi-v7a for armeabi")
                dst_abi_dir = armeabi_v7a_dir

        if not path.exists(dst_abi_dir):
            if lib_dir == "lib":
                if IGNORE_APP_LIB_ABIS:
                    continue
                else:
                    raise Exception("ABI %s is not supported!" % abi)
            else:
                os.makedirs(dst_abi_dir)

        copy(src_lib, dst_abi_dir)

        if is_unkown_dir:
            rpath = path.join(lib_dir, abi, lib_filename)
            unknown_files.append(rpath)

    if is_unkown_dir and unknown_files:
        update_apktool_yml(decompiled_dir, unknown_files)


def update_apktool_yml(decompiled_dir, unknown_files):
    apktool_yml_path = path.join(decompiled_dir, "apktool.yml")

    if not path.exists(apktool_yml_path):
        raise Exception("apktool.yml not found")

    with open(apktool_yml_path, "r") as f:
        lines = f.readlines()

    unknown_files_index = -1
    unknown_files_end = -1

    for i, line in enumerate(lines):
        if line.strip().startswith("unknownFiles:"):
            unknown_files_index = i
            for j in range(i + 1, len(lines)):
                if lines[j] and not lines[j].startswith(" ") and not lines[j].startswith("\t"):
                    unknown_files_end = j
                    break
            if unknown_files_end == -1:
                unknown_files_end = len(lines)
            break

    new_entries = []
    for file_path in unknown_files:
        normalized_path = file_path.replace(os.sep, "/")
        new_entries.append(f"  {normalized_path}: 8\n")

    if unknown_files_index != -1:
        lines[unknown_files_end:unknown_files_end] = new_entries
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append("unknownFiles:\n")
        lines.extend(new_entries)

    with open(apktool_yml_path, "w") as f:
        f.writelines(lines)


def native_class_methods(smali_path, compiled_methods):
    def next_line():
        return fp.readline()

    def handle_annotanion():
        while True:
            line = next_line()
            if not line:
                break
            s = line.strip()
            code_lines.append(line)
            if s == ".end annotation":
                break
            else:
                continue

    def handle_method_body():
        while True:
            line = next_line()
            if not line:
                break
            s = line.strip()
            if s == ".end method":
                break
            elif s.startswith(".annotation runtime") and s.find("Dex2C") < 0:
                code_lines.append(line)
                handle_annotanion()
            else:
                continue

    code_lines = []
    class_name = ""
    with open(smali_path, "r") as fp:
        while True:
            line = next_line()
            if not line:
                break
            code_lines.append(line)
            line = line.strip()
            if line.startswith(".class"):
                class_name = line.split(" ")[-1]
            elif line.startswith(".method"):
                current_method = line.split(" ")[-1]
                param = current_method.find("(")
                name, proto = current_method[:param], current_method[param:]
                if (class_name, name, proto) in compiled_methods:
                    if line.find(" native ") < 0:
                        code_lines[-1] = code_lines[-1].replace(
                            current_method, "native " + current_method
                        )
                    handle_method_body()
                    code_lines.append(".end method\n")

    with open(smali_path, "w") as fp:
        fp.writelines(code_lines)


def native_compiled_dexes(decompiled_dir, compiled_methods):
    # smali smali_classes2 smali_classes3 ...
    classes_output = list(
        filter(lambda x: x.find("smali") >= 0, os.listdir(decompiled_dir))
    )
    todo = []
    for classes in classes_output:
        for method_triple in compiled_methods.keys():
            cls_name, name, proto = method_triple
            cls_name = cls_name[1:-1]  # strip L;
            smali_path = path.join(decompiled_dir, classes, cls_name) + ".smali"
            if path.exists(smali_path):
                todo.append(smali_path)

    for smali_path in todo:
        native_class_methods(smali_path, compiled_methods)


def write_compiled_methods(project_dir, compiled_methods):
    source_dir = path.join(project_dir, "jni", "nc")
    if not path.exists(source_dir):
        os.makedirs(source_dir)

    for method_triple, code in compiled_methods.items():
        full_name = JniLongName(*method_triple)
        filepath = path.join(source_dir, full_name) + ".cpp"
        if path.exists(filepath):
            Logger.warning("Overwrite file %s %s" % (filepath, method_triple))

        try:
            with open(filepath, "w", encoding="utf-8") as fp:
                fp.write('#include "Dex2C.h"\n' + code)
        except Exception as e:
            print(f"{str(e)}\n")

    with open(
        path.join(source_dir, "compiled_methods.txt"), "w", encoding="utf-8"
    ) as fp:
        fp.write("\n".join(list(map("".join, compiled_methods.keys()))))


def archive_compiled_code(project_dir):
    outfile = make_temp_file("-dcc")
    outfile = make_archive(outfile, "zip", project_dir)
    return outfile


def compile_dex(apkfile, filtercfg, obfus, dynamic_register, allow_global):
    parsed_rules = []

    with open(filtercfg, "r", encoding="utf-8") as fp:
        for line in fp:
            rule = line.strip()
            if not rule or rule.startswith("#"):
                continue

            if rule == ".*" and not allow_global:
                Logger.error(
                    "Global catch-all rule (.*) detected\n" +
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n" +
                    "A global wildcard \033[33m(.*)\033[0m will likely break your build.\n" +
                    "Converting all classes to native code is highly unstable and not recommended because:\n\n" +
                    "  1. \033[1mIt hits Android internals:\033[0m Some system classes cannot be converted.\n" +
                    "  2. \033[1mRuntime crashes:\033[0m System-level logic may fail when wrapped in JNI.\n\n" +
                    "\033[1mSuggested Fix:\033[0m Targeted conversion is safer and more reliable. Example:\n" +
                    "  \033[32m- com/some/package/.*;.*\033[0m\n\n" +
                    "If you really need to process everything, bypass this check with:\n" +
                    "  \033[33m--allow-global\033[0m\n" +
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                )
                return {}, {}, []

            parsed_rules.append(rule)

    dex_files = auto_vm(apkfile)
    dex_analysis = analysis.Analysis()

    X_native_method_prototype = {}
    X_compiled_method_code = {}
    X_errors = []

    for dex in dex_files:
        dex_analysis.add(dex)

    for dex in dex_files:
        method_filter = MethodFilter(parsed_rules, dex)

        compiler = Dex2C(dex, dex_analysis, obfus, dynamic_register)

        native_method_prototype = {}
        compiled_method_code = {}
        errors = []

        for m in dex.get_methods():
            method_triple = get_method_triple(m)

            jni_longname = JniLongName(*method_triple)
            full_name = "".join(method_triple)

            if len(jni_longname) > 220:
                Logger.debug("Name to long %s(> 220) %s" % (jni_longname, full_name))
                continue

            if method_filter.should_compile(m):
                Logger.debug("compiling %s" % (full_name))
                try:
                    code = compiler.get_source_method(m)
                except Exception as e:
                    Logger.warning(
                        "compile method failed:%s (%s)" % (full_name, str(e)),
                        exc_info=True,
                    )
                    errors.append("%s:%s" % (full_name, str(e)))
                    X_errors.extend(errors)
                    continue

                if code[0]:
                    compiled_method_code[method_triple] = code[0]
                    native_method_prototype[jni_longname] = code[1]
                    X_native_method_prototype.update(native_method_prototype)
                    X_compiled_method_code.update(compiled_method_code)

    return X_compiled_method_code, X_native_method_prototype, X_errors


def is_apk(name):
    return name.endswith(".apk")


# n
def get_heap_size():
    return


# n
def get_application_name_from_manifest(apk_file):
    a = apk.APK(apk_file)
    manifest_data = a.get_android_manifest_xml()
    application_element = manifest_data.find("application")
    application_name = application_element.get(
        "{http://schemas.android.com/apk/res/android}name", ""
    )
    # If application_name is not a full qualified name but a relative name (.SketchApplication)
    if application_name.startswith("."):
        application_name = a.package + application_name
    return application_name


# n
def get_smali_folders(decompiled_dir):
    folders = os.listdir(decompiled_dir)
    folders = [
        folder
        for folder in folders
        if path.isdir(path.join(decompiled_dir, folder)) and folder.startswith("smali")
    ]
    return folders


# n
def get_application_class_file(decompiled_dir, smali_folders, application_name):
    if not application_name == "":
        fileName = application_name.replace(".", os.sep) + ".smali"

        for smali_folder in smali_folders:
            filePath = path.join(decompiled_dir, smali_folder, fileName)

            if path.exists(filePath):
                return filePath

    return ""
# n
def adjust_application_mk(apkfile, project_dir):
    Logger.info("Adjusting Application.mk file using available abis from apk")

    supported_abis = {"armeabi-v7a", "arm64-v8a", "x86_64", "x86"}
    depreacated_abis = {"armeabi"}
    available_abis = set()

    if is_apk(apkfile):
        zip_file = zipfile.ZipFile(io.BytesIO(bytearray(read(apkfile))), mode="r")

        for file_name in zip_file.namelist():
            if file_name.startswith("lib/"):
                abi_name = file_name.split("/")[1].strip()

                if len(file_name.split("/")) <= 2:
                    continue

                if abi_name in supported_abis:
                    available_abis.add(abi_name)
                elif abi_name in depreacated_abis:
                    Logger.warning(
                        "ABI 'armeabi' is depreacated, using 'armeabi-v7a' instead"
                    )
                    available_abis.add("armeabi-v7a")
                else:
                    raise Exception(
                        f"ABI '{abi_name}' is unsupported, please remove it from apk or use flag --force-keep-libs and try again"
                    )

        if len(available_abis) == 0:
            Logger.info(
                "No lib abis found in apk, using the ones defined in Application.mk file"
            )
            return

        application_mk_path = path.join(project_dir, "jni", "Application.mk")
        temp_application_mk_path = make_temp_file("-application.mk")

        with open(application_mk_path, "r") as application_mk_file:
            with open(temp_application_mk_path, "w") as temp_application_mk_file:
                for line in application_mk_file:
                    if line.startswith("APP_ABI"):
                        line = "APP_ABI := " + " ".join(available_abis) + "\n"
                    temp_application_mk_file.write(line)

        os.remove(application_mk_path)
        copy(temp_application_mk_path, application_mk_path)
    else:
        raise Exception(f"{apkfile} is not an apk file")


def write_dummy_dynamic_register(project_dir):
    source_dir = os.path.join(project_dir, "jni", "nc")
    if not os.path.exists(source_dir):
        os.makedirs(source_dir)
    filepath = os.path.join(source_dir, "DynamicRegister.cpp")
    with open(filepath, "w", encoding="utf-8") as fp:
        fp.write(
            '#include "DynamicRegister.h"\n\nconst char *dynamic_register_compile_methods(JNIEnv *env) { return nullptr; }'
        )


def write_dynamic_register(project_dir, compiled_methods, method_prototypes):
    source_dir = os.path.join(project_dir, "jni", "nc")
    if not os.path.exists(source_dir):
        os.makedirs(source_dir)
    export_list = {}
    # Make export list
    for method_triple in sorted(compiled_methods.keys()):
        full_name = JniLongName(*method_triple)
        if full_name not in method_prototypes:
            raise Exception("Method %s prototype info could not be found" % full_name)
        class_path = method_triple[0][1:-1].replace(".", "/")
        method_name = method_triple[1]
        method_signature = method_triple[2]
        method_native_name = full_name
        method_native_prototype = method_prototypes[full_name]
        if class_path not in export_list:
            export_list[class_path] = []  # methods

        export_list[class_path].append(
            (method_name, method_signature, method_native_name, method_native_prototype)
        )
    if len(export_list) == 0:
        Logger.info("No export methods")
        return

    # Generate extern block and export block
    extern_block = []
    export_block = ["\njclass clazz;\n"]
    export_block_template = 'clazz = env->FindClass("%s");\nif (clazz == nullptr)\n    return "Class not found: %s";\n'
    export_block_template += "const JNINativeMethod export_method_%d[] = {\n%s\n};\n"
    export_block_template += "env->RegisterNatives(clazz, export_method_%d, %d);\n"
    export_block_template += "env->DeleteLocalRef(clazz);\n"
    for index, class_path in enumerate(sorted(export_list.keys())):
        methods = export_list[class_path]
        extern_block.append("\n".join(["extern %s;" % method[3] for method in methods]))

        export_methods = ",\n".join(
            [
                '{"%s", "%s", (void *)%s}' % (method[0], method[1], method[2])
                for method in methods
            ]
        )
        export_block.append(
            export_block_template
            % (class_path, class_path, index, export_methods, index, len(methods))
        )
    export_block.append("return nullptr;\n")
    # Write DynamicRegister.cpp
    filepath = os.path.join(source_dir, "DynamicRegister.cpp")
    with open(filepath, "w", encoding="utf-8") as fp:
        fp.write('#include "DynamicRegister.h"\n\n')
        fp.write("\n".join(extern_block))
        fp.write("\n\nconst char *dynamic_register_compile_methods(JNIEnv *env) {")
        fp.write("\n".join(export_block))
        fp.write("}")


# n
def dcc_main(
    apkfile,
    obfus,
    filtercfg,
    custom_loader,
    outapk,
    project_dir,
    do_compile=True,
    source_archive="project-source.zip",
    dynamic_register=False,
    disable_signing=False,
    allow_global=False,
    enable_ollvm=False,
    ollvm_flags="",
    lib_dir="lib",
):
    if not path.exists(apkfile):
        Logger.error("Input apk file %s does not exist", apkfile)
        return

    if custom_loader.rfind(".") == -1:
        Logger.error(
            "\n[ERROR] Custom Loader must have at least one package, such as \033[31mDemo.%s\033[0m\n",
            custom_loader,
        )
        return

    # If OLLVM is enabled, add ollvm CFLAGS
    if enable_ollvm:
        Logger.warning("You've enabled ollvm flag, make sure your NDK supports it!")
        ollvm_cppflags = f"LOCAL_CPPFLAGS := {ollvm_flags}\n"

        android_mk_path = path.join(project_dir, "jni", "Android.mk")
        with open(android_mk_path, "r+") as file:
            lines = file.readlines()
            for index, line in enumerate(lines):
                if "LOCAL_LDLIBS    := -llog" in line:
                    lines.insert(index + 1, ollvm_cppflags)
                    break
            file.seek(0)
            file.writelines(lines)

    # Modify the dex2c file to use the custom loader path for integrity check
    dex2c_cpp_path = path.join(project_dir, "jni", "nc", "Dex2C.cpp")
    with open(dex2c_cpp_path, "r") as file:
        dex2c_file_data = file.read()

    dex2c_file_data = dex2c_file_data.replace(
        'env->FindClass("dex2c/loader/DccApplication");',
        'env->FindClass("' + custom_loader.replace(".", "/") + '");',
    )
    dex2c_file_data = dex2c_file_data.replace(
        "Java_dex2c_loader_DccApplication", "Java_" + custom_loader.replace(".", "_")
    )

    with open(dex2c_cpp_path, "w") as file:
        file.write(dex2c_file_data)

    if not IGNORE_APP_LIB_ABIS:
        adjust_application_mk(apkfile, project_dir)

    # Convert dex to cpp
    compiled_methods, method_prototypes, errors = compile_dex(
        apkfile, filtercfg, obfus, dynamic_register, allow_global
    )

    if errors:
        Logger.warning("================================")
        Logger.warning("\n".join(errors))
        Logger.warning("================================")

    if len(compiled_methods) == 0:
        Logger.info("No methods compiled! Check your filter file.")
        return

    write_compiled_methods(project_dir, compiled_methods)

    if not do_compile:
        src_zip = archive_compiled_code(project_dir)
        move(src_zip, source_archive)

    if do_compile:
        if dynamic_register:
            write_dynamic_register(project_dir, compiled_methods, method_prototypes)
        else:
            write_dummy_dynamic_register(project_dir)
        build_project(project_dir)

    if is_apk(apkfile) and outapk:
        decompiled_dir = ApkTool.decompile(apkfile)
        native_compiled_dexes(decompiled_dir, compiled_methods)
        copy_compiled_libs(project_dir, decompiled_dir, lib_dir)
        smali_folders = get_smali_folders(decompiled_dir)
        android_mk_file_path = path.join(project_dir, "jni", "Android.mk")

        local_module_value = None
        with open(android_mk_file_path, "r") as android_mk_file:
            for line in android_mk_file:
                if line.startswith("LOCAL_MODULE"):
                    _, local_module_value = line.split(":=", 1)
                    local_module_value = local_module_value.strip()
                    break

        if not local_module_value:
            raise Exception(f"Invalid LOCAL_MODULE defined in {android_mk_file_path}")

        temp_loader = None
        if lib_dir == "lib":
            loader_file_path = "loader/OldApplication.smali"
            temp_loader = make_temp_file("-Loader.smali")

            pattern = r'const-string v0, "[\w\W]+"'
            replacement = f'const-string v0, "{local_module_value}"'

            with open(loader_file_path, "r") as file:
                filedata = file.read()

            filedata = re.sub(pattern, replacement, filedata)
            filedata = filedata.replace(
                "Lamimo/dcc/DccApplication;", f"L{custom_loader.replace('.', '/')};"
            )

            with open(temp_loader, "w") as file:
                file.write(filedata)
        else:
            dcc_loader_path = "loader/DccApplication.smali"
            nativelib_loader_path = "loader/NativeLibLoader.smali"
            temp_dcc_loader = make_temp_file("-Loader.smali")
            temp_nativelib_loader = make_temp_file("-Loader2.smali")

            package = custom_loader.rsplit(".", 1)[0] if "." in custom_loader else custom_loader

            with open(dcc_loader_path, "r") as file:
                dcc_filedata = file.read()

            dcc_filedata = dcc_filedata.replace(
                "Ldex2c/loader/DccApplication;", f"L{custom_loader.replace('.', '/')};"
            ).replace(
                "Ldex2c/loader/NativeLibLoader;", f"L{package.replace('.', '/')}/NativeLibLoader;"
            )

            with open(temp_dcc_loader, "w") as file:
                file.write(dcc_filedata)

            with open(nativelib_loader_path, "r") as file:
                nativelib_filedata = file.read()

            lib_pattern = r'\.field static LIB_NAME:Ljava/lang/String; = "lib([\w\W]+)\.so"'
            lib_replacement = f'.field static LIB_NAME:Ljava/lang/String; = "lib{local_module_value}.so"'
            lib_dir_pattern = r'\.field static MAIN_PATH:Ljava/lang/String; = "lib/"'
            lib_dir_replacement = f'.field static MAIN_PATH:Ljava/lang/String; = "{lib_dir}/"'

            nativelib_filedata = re.sub(lib_pattern, lib_replacement, nativelib_filedata)
            nativelib_filedata = re.sub(lib_dir_pattern, lib_dir_replacement, nativelib_filedata)
            nativelib_filedata = nativelib_filedata.replace(
                "Ldex2c/loader/NativeLibLoader;", f"L{package.replace('.', '/')}/NativeLibLoader;"
            )

            with open(temp_nativelib_loader, "w") as file:
                file.write(nativelib_filedata)

        apk_file_path = apkfile
        application_class_name = get_application_name_from_manifest(apk_file_path)
        file_path = get_application_class_file(
            decompiled_dir, smali_folders, application_class_name
        )

        if application_class_name == "" or file_path == "":
            for smali_folder in smali_folders:
                loader = path.join(
                    decompiled_dir,
                    smali_folder,
                    custom_loader.replace(".", os.sep) + ".smali",
                )
                if path.isfile(loader):
                    Logger.error(
                        f" Please, edit the Custom Loader: \033[31m{custom_loader}\033[0m already exists.\n"
                    )
                    return
            try:
                Logger.info(
                    "\nApplication class not found in the AndroidManifest.xml or doesn't exist in dex, adding \033[32m"
                    + custom_loader
                    + "\033[0m\n"
                )

                if is_windows():
                    modify_application_name(
                        path.join(decompiled_dir, "AndroidManifest.xml"), custom_loader
                    )
                else:
                    check_call(
                        [
                            "java",
                            "-jar",
                            MANIFEST_EDITOR,
                            path.join(decompiled_dir, "AndroidManifest.xml"),
                            custom_loader,
                        ],
                        stderr=STDOUT,
                    )
            except CalledProcessError as e:
                Logger.error(f"Error: {e.returncode} - {e.output}", exc_info=True)
            except Exception as e:
                Logger.error(f"Error: {e}", exc_info=True)
        else:
            Logger.info(
                "\nApplication class from AndroidManifest.xml, \033[32m"
                + application_class_name
                + "\033[0m\n"
            )

            if is_windows():
                modify_application_name(
                    path.join(decompiled_dir, "AndroidManifest.xml"),
                    application_class_name,
                )
            else:
                check_call(
                    [
                        "java",
                        "-jar",
                        MANIFEST_EDITOR,
                        path.join(decompiled_dir, "AndroidManifest.xml"),
                        application_class_name,
                    ],
                    stderr=STDOUT,
                )

            line_to_insert = (
                "    invoke-static {}, L"
                + custom_loader.replace(".", "/")
                + ";->initDcc()V\n"
            )

            code_block_to_append = f"""
                .method static final constructor <clinit>()V
                    .registers 0

                {line_to_insert}

                    return-void
                .end method
                """

            with open(file_path, "r") as file:
                content = file.readlines()

            index = next(
                (i for i, line in enumerate(content) if "<clinit>" in line), None
            )

            if index is not None:
                locals_index = next(
                    (
                        i
                        for i, line in enumerate(content[index:])
                        if ".locals" in line or ".registers" in line
                    ),
                    None,
                )
                if locals_index is not None:
                    loc = re.compile(
                        "(    (?:\\.locals|\\.registers) )(\\d+)\n"
                    ).search(content[index + locals_index])
                    if loc.group(2) == "0":
                        content[index + locals_index] = loc.group(1) + "1" + "\n"
                    content.insert(index + locals_index + 1, line_to_insert)
                else:
                    Logger.error("Couldn't read <clinit> method in Application class")
            else:
                content.append(code_block_to_append)

            with open(file_path, "w") as file:
                file.writelines(content)

        if custom_loader.rfind(".") > -1:
            loaderDir = path.join(
                decompiled_dir,
                smali_folders[-1],
                custom_loader[0 : custom_loader.rfind(".")].replace(".", os.sep),
            )
            if not path.isdir(loaderDir):
                os.makedirs(loaderDir)
        if temp_loader:
            copy(
            temp_loader,
            path.join(
                decompiled_dir,
                smali_folders[-1],
                custom_loader.replace(".", os.sep) + ".smali",
            ),
        )
        else:
            copy(
                temp_dcc_loader,
                path.join(
                    decompiled_dir,
                    smali_folders[-1],
                    custom_loader.replace(".", os.sep) + ".smali",
                ),
            )
            copy(
                temp_nativelib_loader,
                path.join(
                    decompiled_dir,
                    smali_folders[-1],
                    package.replace(".", os.sep),
                    "NativeLibLoader.smali",
                ),
            )
        unsigned_apk = ApkTool.compile(decompiled_dir)
        zipalign(unsigned_apk, outapk)
        if not disable_signing:
            sign(outapk, outapk)


sys.setrecursionlimit(5000)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument("-a", "--input", help="Input apk file path", required=True)
    parser.add_argument("-o", "--out", help="Output apk file path", required=True)
    parser.add_argument(
        "-p",
        "--obfuscate",
        action="store_true",
        default=False,
        help="Obfuscate string constants.",
    )
    parser.add_argument(
        "-d",
        "--dynamic-register",
        action="store_true",
        default=False,
        help="Export native methods using RegisterNatives.",
    )
    parser.add_argument(
        "--filter", default="filter.txt", help="Method filters configuration file."
    )
    parser.add_argument(
        "--custom-loader",
        default="dex2c.loader.DccApplication",
        help="Loader class, default: dex2c.loader.DccApplication",
    )
    parser.add_argument(
        "--custom-lib-dir",
        default="lib/",
        help="Custom library directory, default: lib/"
    )
    parser.add_argument(
        "--skip-synthetic",
        action="store_true",
        default=False,
        help="Skip synthetic methods in all classes.",
    )
    parser.add_argument(
        "--no-build",
        action="store_true",
        default=False,
        help="Do not build the compiled code",
    )
    parser.add_argument(
        "--force-keep-libs",
        action="store_true",
        default=False,
        help="Forcefully keep the lib abis defined in Application.mk, regardless of the abis already available in the apk",
    )
    parser.add_argument("--source-dir", help="The compiled cpp code output directory.")
    parser.add_argument(
        "--project-archive",
        default="project-source.zip",
        help="Converted cpp code, compressed as zip output file.",
    )
    parser.add_argument(
        "--disable-signing",
        action="store_true",
        default=False,
        help="Disable APK signing.",
    )
    parser.add_argument(
        "--allow-global",
        action="store_true",
        help="Allow global filter rules like '.*' (not recommended)",
    )

    args = vars(parser.parse_args())
    input_apk = args["input"]
    out_apk = args["out"]
    obfus = args["obfuscate"]
    filtercfg = args["filter"]
    custom_loader = args["custom_loader"]
    custom_lib_dir = args["custom_lib_dir"]
    SKIP_SYNTHETIC_METHODS = args["skip_synthetic"]
    IGNORE_APP_LIB_ABIS = args["force_keep_libs"]
    do_compile = not args["no_build"]
    source_archive = args["project_archive"]
    dynamic_register = args["dynamic_register"]
    disable_signing = args["disable_signing"]
    allow_global = args["allow_global"]
    enable_ollvm = False
    ollvm_flags = ""

    if args["source_dir"]:
        project_dir = args["source_dir"]
    else:
        project_dir = None

    dcc_cfg = {}
    with open("dcc.cfg") as fp:
        dcc_cfg = json.load(fp)

    if "ndk_dir" in dcc_cfg and path.exists(dcc_cfg["ndk_dir"]):
        ndk_dir = dcc_cfg["ndk_dir"]
        if is_windows():
            NDKBUILD = path.join(ndk_dir, "ndk-build.cmd")
        else:
            NDKBUILD = path.join(ndk_dir, "ndk-build")
        NDKBUILD = os.path.normpath(NDKBUILD)

        if not path.exists(NDKBUILD):
            raise Exception("Invalid ndk_dir path, file not found at " + NDKBUILD)

    if "apktool" in dcc_cfg and path.exists(dcc_cfg["apktool"]):
        APKTOOL = dcc_cfg["apktool"]

    if "ollvm" in dcc_cfg and dcc_cfg["ollvm"]["enable"]:
        enable_ollvm = True
        ollvm_flags = dcc_cfg["ollvm"]["flags"]

    lib_dir = dcc_cfg["lib_dir"]
    if custom_lib_dir != "lib/":
        lib_dir = custom_lib_dir
    lib_dir = lib_dir.rstrip("/")

    show_logging(level=INFO)

    # n
    # Must be invoked first before invoking any other method
    create_tmp_directory()

    if project_dir:
        if not path.exists(project_dir):
            copytree("project", project_dir)
    else:
        project_dir = make_temp_dir("dcc-project-")
        rmtree(project_dir)
        copytree("project", project_dir)

    try:
        dcc_main(
            input_apk,
            obfus,
            filtercfg,
            custom_loader,
            out_apk,
            project_dir,
            do_compile,
            source_archive,
            dynamic_register,
            disable_signing,
            allow_global,
            enable_ollvm,
            ollvm_flags,
            lib_dir,
        )
    except Exception as e:
        Logger.error("Compile %s failed!" % input_apk, exc_info=True)
        print(f"{str(e)}")
    finally:
        clean_tmp_directory()
