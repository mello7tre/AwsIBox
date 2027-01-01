import os
import python_minifier
from copy import deepcopy
from pathlib import PurePath
from . import cfg, logger
from troposphere import (
    FindInMap,
    If,
    Ref,
    Select,
    Split,
    Sub,
    ImportValue,
    And,
    Equals,
    Condition,
    Not,
    Or,
    Join,
    GetAtt,
    Export,
    GetAZs,
    Tags,
)


def fake_func_to_avoid_flake8_error_for_unused_import_of_method_used_in_eval():
    Export
    GetAtt
    GetAZs
    Join
    Tags


def do_no_override(action):
    if action is True:
        cfg.no_override = True
    else:
        cfg.no_override = False


def ibox_eval(code, conf={}):
    # ALL cfg.BUILD_ENVS keys can be used in yaml and resolved inside get_endvalue
    if "__builtins__" not in cfg.BUILD_ENVS:
        cfg.BUILD_ENVS.update(globals())

    return eval(code, cfg.BUILD_ENVS, conf)


def iboxif(if_wrapper, mapname, value):
    condname = if_wrapper[0].replace("IBOX_MAPNAME", mapname)
    condname = parse_ibox_key(condname)
    condvalues = []
    for i in if_wrapper[1:3]:
        if isinstance(i, str) and i.startswith(cfg.EVAL_FUNCTIONS_IN_CFG):
            v = ibox_eval(i)
        else:
            v = i
        condvalues.append(v)

    if condvalues[0] == "IBOX_IFVALUE":
        value = If(condname, value, condvalues[1])
    else:
        value = If(condname, condvalues[0], value)

    return value


def parse_ibox_key(value, conf={}):
    if not isinstance(value, str):
        return value
    if value.startswith(cfg.EVAL_PYTHON_FUNCTIONS_IN_CFG):
        return ibox_eval(value, conf)
    for key in cfg.IBOX_SPECIAL_KEYS:
        if key in value:
            if key in conf:
                value = value.replace(key, str(conf[key]))
            else:
                value = value.replace(key, str(cfg.BUILD_ENVS.get(key, "")))
    if "IBOX_RESNAME" in cfg.BUILD_ENVS:
        value = value.replace("_", cfg.BUILD_ENVS.IBOX_RESNAME)
    value = value.replace(".", "")

    return value


def get_endvalue(
    param,
    ssm=False,
    condition=False,
    nocondition=False,
    nolist=False,
    inlist=False,
    split=False,
    issub=False,
    strout=False,
    fixedvalues=None,
    mapinlist=False,
    no_check_for_mappedvalues=False,
    add_override=True,
):
    if not fixedvalues:
        # set default if not defined
        fixedvalues = cfg.fixedvalues

    def _get_overridevalue(param, value, condname=None):
        if param not in cfg.Parameters and condname in cfg.Parameters:
            param = condname
        if (
            cfg.no_override is False
            and add_override
            and param in cfg.Parameters
            and param in list(cfg.fixedvalues) + cfg.mappedvalues
        ):
            override_value = If(f"{param}Override", Ref(param), value)
        else:
            override_value = value

        return override_value

    def _get_value():
        # if param in fixedvalues means its value do not changes
        # based on Env/Region so hardcode the value.
        if param in fixedvalues:
            value = value_by_ibox_eval(fixedvalues[param])
        # ... otherway use mapping
        elif no_check_for_mappedvalues or param in cfg.mappedvalues:
            value = FindInMap(Ref("EnvShort"), Ref("AWS::Region"), param)
        # .. or return relative paramter
        elif param in cfg.Parameters:
            return Ref(param)
        else:
            raise ValueError(f"{param} not present in mappedvalues.")

        if strout is True and isinstance(value, int):
            value = str(value)

        if nolist is True and isinstance(value, list):
            value = ",".join(value)

        if issub:
            value = Sub(value)

        return value

    value = _get_value()

    if mapinlist is not False:
        value = Select(mapinlist, value)

    if condition or nocondition:
        if condition is True or nocondition is True:
            condname = param
        elif condition:
            condname = condition
        elif nocondition:
            condname = nocondition

        value = _get_overridevalue(param, value, condname)

        value = If(
            condname,
            value if condition else Ref("AWS::NoValue"),
            Ref("AWS::NoValue") if condition else value,
        )
    else:
        value = _get_overridevalue(param, value)

    if split is not False:
        value = Select(split, Split(",", value))

    if inlist is not False:
        value = Select(inlist, value)

    return value


def get_expvalue(param, stack=False, prefix=""):
    v = ""
    if stack:
        v = ImportValue(
            Sub("%s-${%s}" % (param, stack), **{stack: get_endvalue(stack)})
        )
    elif not isinstance(param, str):
        v = ImportValue(Sub("%s${ImportName}" % prefix, **{"ImportName": param}))
    else:
        v = ImportValue(param)

    return v


def get_subvalue(substring, subvar, stack=False):
    submap = {}
    found = substring.find("${")

    while found != -1:
        posindex = found + 2
        myindex = substring[posindex]
        mytype = substring[posindex + 1]
        # M = Mapped, E = Exported
        if myindex.isdigit() and mytype in ["M", "E"]:
            listitem = subvar[int(myindex) - 1] if isinstance(subvar, list) else subvar
            stackitem = stack[int(myindex) - 1] if isinstance(stack, list) else stack
            if mytype == "M":
                submap[listitem] = get_endvalue(listitem)
            else:
                submap[listitem] = get_expvalue(listitem, stackitem)

            substring = substring.replace(
                "${%s%s}" % (myindex, mytype), "${%s}" % listitem
            )

        found = substring.find("${", posindex)

    v = Sub(substring, **submap)

    return v


def get_dictvalue(key, mapname=""):
    # save value
    ibox_indexname = cfg.BUILD_ENVS.IBOX_INDEXNAME

    if isinstance(key, list):
        value = [get_dictvalue(k) for k in key]
    elif isinstance(key, dict) and "IBOX_LIST" in key:
        # Usefull for KMS policy and other generic dict properties
        value = []
        key_iboxlist = key["IBOX_LIST"]
        for i, k in deepcopy(key).items():
            if i == "IBOX_LIST":
                continue
            # parse IBOX_IF
            if_wrapper = k.pop("IBOX_IF", [])
            prop_obj = {j: get_dictvalue(w) for j, w in k.items()}
            if isinstance(key_iboxlist, dict):
                # temporay replace IBOX_INDEXNAME with the key name of each element
                cfg.BUILD_ENVS.IBOX_INDEXNAME = i
                # update every element in the list with the content of dict IBOX_LIST
                prop_obj.update(get_dictvalue(key_iboxlist))
            if if_wrapper:
                value.append(iboxif(if_wrapper, "", prop_obj))
            else:
                value.append(prop_obj)
    elif isinstance(key, dict):
        for i in list(key.keys()):
            # parse IBOX_CODE key
            ibox_code_key = f"{i}.IBOX_CODE"
            if ibox_code_key in key:
                key[i] = key[ibox_code_key]
                del key[ibox_code_key]
        value = {
            i: get_dictvalue(k, mapname=f"{mapname}{i}" if mapname else "")
            for i, k in key.items()
        }
    elif isinstance(key, str):
        if key.startswith(cfg.EVAL_FUNCTIONS_IN_CFG):
            value = ibox_eval(key)
        elif mapname and mapname in cfg.mappedvalues:
            value = get_endvalue(mapname)
        else:
            value = key
    else:
        value = key

    # restore value
    cfg.BUILD_ENVS.IBOX_INDEXNAME = ibox_indexname

    return value


def get_condition(
    cond_name,
    cond,
    value2,
    key=None,
    OrExtend=[],
    mapinlist=False,
    nomap=None,
    parse_value=True,
):
    def _get_value_data(cond_name, value, mapinlist, nomap):
        key_name = value

        if isinstance(value, FindInMap):
            map_name = value.data["Fn::FindInMap"][0]
            key_name = value.data["Fn::FindInMap"][1]
            value_name = value.data["Fn::FindInMap"][2]
            if not value_name and cond_name:
                value_name = cond_name

            value_param = FindInMap(map_name, Ref(key_name), value_name)
            value_map = FindInMap(map_name, get_endvalue(key_name), value_name)
        elif isinstance(value, Select):
            select_index = value.data["Fn::Select"][0]
            select_list = value.data["Fn::Select"][1]

            if hasattr(select_list, "data") and "Fn::Split" in select_list.data:
                split_sep = select_list.data["Fn::Split"][0]
                key_name = select_list.data["Fn::Split"][1]
                select_value_param = Split(split_sep, Ref(key_name))
                select_value_map = Split(split_sep, get_endvalue(key_name))
            else:
                key_name = select_list
                select_value_param = Ref(select_list)
                select_value_map = get_endvalue(select_list)

            value_param = Select(select_index, select_value_param)
            value_map = Select(select_index, select_value_map)
        elif value in list(cfg.fixedvalues) + cfg.mappedvalues:
            value_param = Ref(value)
            # Used new param "mapinlist" when you have a mapped value in a list
            # but multiple values as override parameters
            if mapinlist:
                value_map = get_endvalue(mapinlist[0], mapinlist=mapinlist[1])
            elif nomap:
                # if nomap need to avoid checking that value does exist in mappedvalues
                value_map = get_endvalue(value, no_check_for_mappedvalues=True)
            else:
                value_map = get_endvalue(value)
        elif value in cfg.Parameters:
            value_param = Ref(value)
            value_map = get_endvalue(value)
        else:
            value_param = value_map = value

        return key_name, value_param, value_map

    def _get_value_override_condition(key_name, value):
        override_list = []
        if (
            key_name in cfg.Parameters
            and key_name in list(cfg.fixedvalues) + cfg.mappedvalues
            and not nomap
        ):
            key_override = f"{key_name}Override"
            override_list = [
                And(
                    Condition(key_override),
                    cond_param_param,
                ),
                And(
                    Not(Condition(key_override)),
                    cond_map_map,
                ),
            ]

        return override_list

    if not key:
        key = cond_name

    # record current state
    override_state = cfg.no_override
    do_no_override(True)

    key, value1_param, value1_map = _get_value_data(cond_name, key, mapinlist, nomap)

    if parse_value:
        value2, value2_param, value2_map = _get_value_data(
            cond_name, value2, mapinlist=False, nomap=None
        )
    else:
        value2_param = value2_map = value2

    # if beginning state was False set it back
    if not override_state:
        do_no_override(False)

    cond_param_param = Equals(value1_param, value2_param)
    cond_map_map = Equals(value1_map, value2_map)
    cond_map_param = cond_param_map = None

    if value1_param != value1_map and value2_param != value2_map:
        cond_map_param = Equals(value1_map, value2_param)
        cond_param_map = Equals(value1_param, value2_map)

    if cond == "not_equals":
        cond_param_param = Not(cond_param_param)
        cond_map_map = Not(cond_map_map)
        if cond_map_param and cond_param_map:
            cond_map_param = Not(cond_map_param)
            cond_param_map = Not(cond_param_map)

    if (
        key in cfg.Parameters
        and key in list(cfg.fixedvalues) + cfg.mappedvalues
        and not nomap
    ):
        key_override = f"{key}Override"
        condition = Or(
            And(
                Condition(key_override),
                cond_param_param,
            ),
            And(
                Not(Condition(key_override)),
                cond_map_map,
            ),
        )
        if (
            value2 in cfg.Parameters
            and value2 in list(cfg.fixedvalues) + cfg.mappedvalues
            and parse_value
            and cond_map_param
            and cond_param_map
        ):
            value2_override = f"{value2}Override"
            condition = Or(
                And(
                    Condition(key_override),
                    Condition(value2_override),
                    cond_param_param,
                ),
                And(
                    Condition(key_override),
                    Not(Condition(value2_override)),
                    cond_param_map,
                ),
                And(
                    Not(Condition(key_override)),
                    Condition(value2_override),
                    cond_map_param,
                ),
                And(
                    Not(Condition(key_override)),
                    Not(Condition(value2_override)),
                    cond_map_map,
                ),
            )
        if OrExtend:
            condition.data["Fn::Or"].extend(OrExtend)
    elif nomap:
        condition = cond_param_param
    else:
        condition = cond_map_map

    if cond_name:
        condition = {cond_name: condition}

    return condition


def get_resvalue(resname, propname):
    res = cfg.Resources[resname]

    loc = propname.find(".")
    while loc > 0:
        prop = propname[0:loc]
        res = getattr(res, prop)
        propname = propname[loc + 1 :]
        loc = propname.find(".")

    return getattr(res, propname)


# check if value start with python method and use ibox_eval to run code
def value_by_ibox_eval(value):
    if isinstance(value, list):
        value = [
            ibox_eval(r) if str(r).startswith(cfg.EVAL_FUNCTIONS_IN_CFG) else r
            for r in value
        ]
    if isinstance(value, str):
        value = (
            ibox_eval(value.replace("\n", ""))
            if value.startswith(cfg.EVAL_FUNCTIONS_IN_CFG)
            else value
        )

    return value


def import_lambda(name, code=None):
    TK_IN_LBD = "IBOX_CODE_IN_LAMBDA"

    def _parse_lambda(data):
        code_lines = data.splitlines(keepends=True)

        file_lines = []
        # parse lambda code for Token IBOX CODE
        for x in code_lines:
            if x.startswith(cfg.EVAL_FUNCTIONS_IN_CFG):
                value = ibox_eval(x)
            elif x.startswith(TK_IN_LBD):
                value = '"'
            elif TK_IN_LBD in x:
                # parse minified/inline code
                tks = x.split(TK_IN_LBD)
                for n, l in enumerate(tks):
                    if n % 2 == 0:
                        file_lines.append(tks[n])
                    else:
                        file_lines.append(eval(tks[n]))
                continue
            else:
                value = "".join(x)

            file_lines.append(value)

        return file_lines

    # inline code (Ex cloudfront functions)
    if code:
        return _parse_lambda(code)

    parent_dir_name = os.path.dirname(os.path.realpath(__file__))
    lambda_file = os.path.join(os.getcwd(), "lib/lambdas/%s.code" % name)
    if not os.path.exists(lambda_file):
        lambda_file = os.path.join(parent_dir_name, "lambdas/%s.code" % name)
    try:
        lambda_file_trunk = os.path.join(*PurePath(lambda_file).parts[-3:])
        with open(lambda_file, "r") as f:
            fdata = f.read()

            try:
                # try to minify using python_minifier
                code = python_minifier.minify(fdata, preserve_shebang=False)
                if len(code) > 4096:
                    logger.debug(
                        f"{lambda_file_trunk} > 4096, trying to minify it using a more aggressive option [rename_globals=True]"
                    )
                    code = python_minifier.minify(
                        fdata, rename_globals=True, preserve_globals=["lambda_handler"]
                    )
            except Exception:
                code = fdata

            if len(code) > 4096:
                logger.warning(f"Inline lambda {lambda_file_trunk} {len(code)} > 4096")

            return _parse_lambda(code)

    except IOError:
        logger.warning(f"Lambda code {name} not found")
        exit(1)
    except Exception as e:
        logger.error(e)
