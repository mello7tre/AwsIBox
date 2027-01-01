import sys
import json
from copy import deepcopy
from pprint import pprint
from troposphere import (
    AWSProperty,
    PropsDictType,
    policies,
    And,
    Condition,
    Equals,
    If,
    Join,
    Not,
    Output,
    Parameter,
    Ref,
    Select,
    Tags,
)
from troposphere.autoscaling import Tags as asgTags

from . import cfg, logger
from .RP import RP_to_cfg
from .values import (
    get_endvalue,
    get_dictvalue,
    get_condition,
    parse_ibox_key,
    ibox_eval,
    iboxif,
)


class IBOX_Custom_Obj(AWSProperty):
    props: PropsDictType = {
        "Value": (str, True),
        "ValuePrepend": (str, False),
    }


def stack_add_res():
    for n, v in cfg.Parameters.items():
        # Automatically create override conditions for parameters
        if n in list(cfg.fixedvalues) + cfg.mappedvalues:
            if n.endswith("InstanceType"):
                default = "default"
            elif n == "SecurityGroups":
                default = cfg.SECURITY_GROUPS_DEFAULT
            else:
                default = ""

            condition = (
                {f"{n}Override": Not(Equals(Select(0, Ref(n)), default))}
                if v.Type == "CommaDelimitedList"
                else {f"{n}Override": Not(Equals(Ref(n), default))}
            )

            add_obj(condition)
        # End
        cfg.template.add_parameter(v)

    for n, v in cfg.Conditions.items():
        cfg.template.add_condition(n, v)

    for n, v in cfg.Mappings.items():
        cfg.template.add_mapping(n, v)

    for n, v in cfg.Resources.items():
        cfg.template.add_resource(v)

    for n, v in cfg.Outputs.items():
        add_objoutput(v)
        cfg.template.add_output(v)

    cfg.template.set_metadata(get_dictvalue(cfg.Metadata, mapname="Metadata"))

    # empty
    cfg.Parameters.clear()
    cfg.Conditions.clear()
    cfg.Mappings.clear()
    cfg.Resources.clear()
    cfg.Outputs.clear()
    cfg.Metadata.clear()


def add_obj(obj):
    if isinstance(obj, list):
        for n in obj:
            add_obj(n)
    elif isinstance(obj, Parameter):
        cfg.Parameters[obj.title] = obj
    elif isinstance(obj, dict):
        cfg.Conditions.update(obj)
    elif isinstance(obj, Output):
        cfg.Outputs[obj.title] = obj
    else:
        title = obj.title
        if hasattr(obj, "resource_type"):
            # if AWSObject add obj to resources
            add_to = "Resources"
        else:
            # otherway add it to OBJS, usefull to include it later
            add_to = "OBJS"
            if hasattr(obj, "Condition"):
                # Condition is not supported on Resource properties, but use it
                # to wrap obj in an If Condition - needed for LambdaFunctionAssociation
                cond_name = parse_ibox_key(obj.Condition)
                del obj.properties["Condition"]
                obj = If(cond_name, obj, Ref("AWS::NoValue"))

        getattr(cfg, add_to)[title] = obj


def add_objoutput(res):
    try:
        iboxprops = res.IBOX_PROPS
    except Exception:
        pass
    else:
        mapname = iboxprops["MAP"][res.title]

        if isinstance(res.Value, str):
            join_list = []
            for n in res.Value.split():
                n = n.strip()
                if n.startswith("${"):
                    n = n.strip("${}")
                    obj = iboxprops[f"{mapname}{n}"][0]
                    propname = iboxprops[f"{mapname}{n}"][1]
                    n = getattr(obj, propname)
                    if isinstance(n, list):
                        # if obj property value is a list, use Join to transform in string
                        n_list = []
                        for i in n:
                            n_list.append(i)
                        n = Join(",", n_list)
                elif n.startswith(cfg.EVAL_FUNCTIONS_IN_CFG):
                    n = ibox_eval(n, {"IBOX_MAPNAME": mapname})
                join_list.append(n)

            res.Value = Join("", join_list)
        else:
            # output use relative resource condition if do not have one
            # i do this only if Value is not a string
            # i need Condition only if using Ref for getting the resource
            try:
                condition = res.Condition
            except Exception:
                try:
                    # look for condition on current-resource
                    res.Condition = iboxprops[f"{mapname}Condition"][0].Condition
                except Exception:
                    # look for condition on root-resource
                    if hasattr(iboxprops["OBJ"], "Condition"):
                        res.Condition = iboxprops["OBJ"].Condition
            else:
                # Use a fake Condition wih value None in cfg to avoid creating a condition
                if condition == "None":
                    del res.properties["Condition"]

        del res.properties["IBOX_PROPS"]


def populate(
    obj,
    mapname="",
    indexname="",
    linked_obj_name="",
    linked_obj_index="",
    res_obj_type=None,
):
    cfg.BUILD_ENVS.IBOX_RESNAME = obj.title
    cfg.BUILD_ENVS.IBOX_PROPNAME = ""
    if "IBOX_MAPNAME" not in cfg.BUILD_ENVS or mapname:
        cfg.BUILD_ENVS.IBOX_MAPNAME = mapname
    if "IBOX_INDEXNAME" not in cfg.BUILD_ENVS or indexname:
        cfg.BUILD_ENVS.IBOX_INDEXNAME = indexname
    if "IBOX_LINKED_OBJ_NAME" not in cfg.BUILD_ENVS or linked_obj_name:
        cfg.BUILD_ENVS.IBOX_LINKED_OBJ_NAME = linked_obj_name
    if "IBOX_LINKED_OBJ_INDEX" not in cfg.BUILD_ENVS or linked_obj_index:
        cfg.BUILD_ENVS.IBOX_LINKED_OBJ_INDEX = linked_obj_index

    # create a dict where i will put all property with a flat hierarchy
    # with the name equals to the mapname and the relative value.
    # Later i will assign this dict to the relative output object using
    # IBOX_OUTPUT
    if "IBOX_PROPS" not in cfg.BUILD_ENVS:
        IBOX_PROPS = {"MAP": {}, "OBJ": obj}

    res_obj_type = getattr(obj, "resource_type", res_obj_type)

    def _get_obj(obj, key, obj_propname, mapname):
        props = obj.props
        mapname_obj = f"{mapname}{obj_propname}"

        def _skip_by_ibox_enabled_key(v):
            if isinstance(v, dict):
                if v.get("IBOX_ENABLED") is False:
                    return True
                if ibox_eval(v.get("IBOX_ENABLED_IF", "True")) is False:
                    return True

            return False

        def _get_obj_tags():
            prop_list = []
            for k, v in key[obj_propname].items():
                try:
                    v["Value"]
                except Exception:
                    pass
                else:
                    v["Value"] = get_endvalue(f"{mapname_obj}{k}Value")

                try:
                    if_wrapper = v["IBOX_IF"]
                except Exception:
                    pass
                else:
                    del v["IBOX_IF"]
                    v = iboxif(if_wrapper, mapname, v)

                prop_list.append(v)

            obj_tags = Tags()
            obj_tags.tags = prop_list

            return obj_tags

        obj_class = obj.__class__.__name__
        obj_mod_name = obj.__module__
        prop_class = props.get(obj_propname, [None])[0]
        # print(f"TYPE: {res_obj_type}, CLASS: {obj_class}, PROP: {obj_propname}")

        if obj_propname in ["CreationPolicy", "UpdatePolicy"]:
            # detect attributes as CreationPolicy not included in obj properties
            prop_class = getattr(policies, obj_propname)
        elif callable(prop_class) and prop_class.__name__ not in [
            "validate_variables_name",
            "policytypes",
        ]:
            # find out if troposphere class names differ from cloudformation ones
            tropo_class_map = cfg.TROPO_CLASS_TO_CFM.get(res_obj_type, {})

            if obj_class in tropo_class_map:
                # obj_class is tropo class and i need to found out cfm class
                tropo_class = tropo_class_map[obj_class]
                if isinstance(tropo_class, list) and obj_propname in tropo_class:
                    # trick to skip processing using CloudFormationResourceSpecification
                    # need this for tropo AwsvpcConfiguration as real class name is AwsVpcConfiguration [upper V]
                    obj_mod_name = None
                else:
                    obj_class = tropo_class
                tropo_to_cfm = True
            else:
                tropo_to_cfm = False

            # use CloudFormationResourceSpecification to find out class names
            try:
                res_obj_propname = cfg.cfm_res_spec["PropertyTypes"][
                    f"{res_obj_type}.{obj_class}"
                ]["Properties"][obj_propname]
            except Exception:
                try:
                    res_obj_propname = cfg.cfm_res_spec["ResourceTypes"][res_obj_type][
                        "Properties"
                    ][obj_propname]
                except Exception:
                    res_obj_propname = None

            if res_obj_propname:
                obj_prop_type = res_obj_propname.get("Type")
                prop_class_type = res_obj_propname.get("ItemType")
                if not prop_class_type:
                    prop_class_type = obj_prop_type
                if not prop_class_type:
                    prop_class_type = res_obj_propname.get("PrimitiveType")

                # print(f"PROP_CLASS_TYPE: {prop_class_type}")

                if not tropo_to_cfm and obj_class in tropo_class_map.values():
                    # obj_class is cfm class and i need to directly get tropo class
                    prop_class_type = next(
                        (k for k, v in tropo_class_map.items() if v == obj_class), None
                    )

                try:
                    prop_class = getattr(sys.modules[obj_mod_name], prop_class_type)
                except Exception:
                    pass
                else:
                    if obj_prop_type == "List":
                        prop_class = [prop_class]

        # print(f"PROP_CLASS: {prop_class}")

        # obj_propname is a class, usually Tropo AWSProperty
        if isinstance(prop_class, type):
            # If object already have that props, object class is
            # the existing already defined object,
            # so extend its property with auto_get_props
            if obj_propname in obj.properties:
                prop_obj = obj.properties[obj_propname]
            else:
                prop_obj = prop_class()

            if prop_class.__bases__[0].__name__ in ["AWSProperty", "AWSAttribute"]:
                # skip processing disabled sub-objects
                if _skip_by_ibox_enabled_key(key[obj_propname]):
                    return

                _populate(
                    prop_obj,
                    key=key[obj_propname],
                    mapname=mapname_obj,
                )
                # Check for incomplete AWSProperty object and set obj to None to skip it
                try:
                    prop_obj.to_dict()
                except Exception:
                    prop_obj = None
            elif prop_class.__name__ == "dict":
                prop_obj = get_dictvalue(key[obj_propname])
            elif prop_class.__name__ == "Tags":
                prop_obj = _get_obj_tags()
            elif prop_class.__name__ == "str" and obj_propname in [
                "LifecyclePolicyText",
                "LifecyclePolicy",
                "RepositoryPolicy",
                "InlinePolicy",
            ]:
                # str but can be represented as dict Ex. ECR LifecyclePolicyText, SSO InlinePolicy
                prop_obj = json.dumps(get_dictvalue(key[obj_propname]))

            return prop_obj

        # obj_propname is are Tropo Tags
        elif (
            isinstance(prop_class, tuple)
            and any(n in prop_class for n in [Tags, asgTags])
        ) or (
            callable(prop_class) and prop_class.__name__ in ["validate_tags_or_list"]
        ):
            prop_obj = _get_obj_tags()

            return prop_obj

        # obj_propname is List of Tropo AWSProperty
        elif (
            isinstance(prop_class, list)
            and isinstance(prop_class[0], type)
            and prop_class[0].__bases__[0].__name__ == "AWSProperty"
        ):
            prop_list = []
            prop_class = prop_class[0]

            # save IBOX_REFNAME
            if "IBOX_REFNAME" in cfg.BUILD_ENVS:
                setattr(
                    cfg.BUILD_ENVS,
                    f"IBOX_REFNAME@{mapname}",
                    cfg.BUILD_ENVS["IBOX_REFNAME"],
                )

            for o, v in key[obj_propname].items():
                # skip processing disabled sub-objects
                if _skip_by_ibox_enabled_key(v):
                    continue

                # for a list of properties set IBOX_PROPNAME to the name of property
                cfg.BUILD_ENVS.IBOX_PROPNAME = o

                # set IBOX_BASE_KEYNAME to the key name of the more recent (in tree) IBOX_BASE object/resource
                try:
                    v["IBOX_BASE_REF"]
                except Exception:
                    pass
                else:
                    cfg.BUILD_ENVS.IBOX_BASE_KEYNAME = o

                if o == "IBOX_IF":
                    # element named IBOX_IF must no be parsed
                    # is needed for wrapping whole returned obj in _populate
                    continue
                name_o = str(o)
                mapname_o = f"{mapname_obj}{name_o}"
                prop_obj = prop_class()

                _populate(prop_obj, key=v, mapname=mapname_o)

                # trick to wrapper single obj in If Condition
                try:
                    if_wrapper = v["IBOX_IF"]
                except Exception:
                    prop_list.append(prop_obj)
                else:
                    prop_list.append(iboxif(if_wrapper, mapname, prop_obj))

            # restore IBOX_REFNAME
            if f"IBOX_REFNAME@{mapname}" in cfg.BUILD_ENVS:
                cfg.BUILD_ENVS.IBOX_REFNAME = cfg.BUILD_ENVS[f"IBOX_REFNAME@{mapname}"]

            if prop_list:
                return prop_list

        # obj_propname is a dict as KSM Key KeyPolicy
        elif (
            isinstance(prop_class, tuple)
            and isinstance(prop_class[0], type)
            and prop_class[0].__name__ == "dict"
        ) or (
            callable(prop_class)
            and prop_class.__name__ in ["policytypes", "validate_variables_name"]
        ):
            return get_dictvalue(key[obj_propname])

    def _populate(obj, key=None, mapname=None, rootdict=None):
        if not mapname:
            mapname = obj.title
        if rootdict:
            key = rootdict
            mapname = ""
        if not key:
            key = getattr(cfg, mapname)

        if key.get("IBOX_TITLE"):
            cfg.BUILD_ENVS.IBOX_TITLE = parse_ibox_key(key["IBOX_TITLE"])

        def _try_PCO_in_obj(key):
            def _parameter(k):
                for n, v in k.items():
                    if not ibox_eval(v.get("IBOX_ENABLED_IF", "True")):
                        continue
                    n = parse_ibox_key(n)
                    parameter = Parameter(n)
                    _populate(parameter, rootdict=v)
                    add_obj(parameter)

            def _condition(k):
                for n, v in k.items():
                    n = parse_ibox_key(n)
                    if v == "IBOX_SKIP":
                        continue
                    condition = {n: ibox_eval(v)}
                    add_obj(condition)

            def _output(k):
                for n, v in k.items():
                    n = parse_ibox_key(n)

                    # if ojbect have Condition and output not propagate it
                    if "Condition" in key and "Condition" not in v:
                        v["Condition"] = key["Condition"]

                    if not ibox_eval(v.get("IBOX_ENABLED_IF", "True")):
                        continue

                    output = Output(n)
                    _populate(output, rootdict=v)
                    # alter troposphere obj and add IBOX property
                    output.props["IBOX_PROPS"] = (dict, False)
                    # starting from troposphere 3.0 propnames is a set
                    output.propnames = list(output.propnames) + ["IBOX_PROPS"]
                    # assign auto_get_props populated obj to IBOX property
                    output.IBOX_PROPS = IBOX_PROPS
                    output.IBOX_PROPS["MAP"][n] = mapname
                    add_obj(output)

            func_map = {
                "IBOX_PARAMETER": _parameter,
                "IBOX_CONDITION": _condition,
                "IBOX_OUTPUT": _output,
            }
            for pco in list(func_map.keys()):
                try:
                    k = key[pco]
                except Exception:
                    pass
                else:
                    func_map[pco](k)

        def _auto_PO(name, conf, mode, value=""):
            conf = dict(conf)
            if "p" in mode:
                parameter_base = {"Description": "Empty for mapped value"}
                parameter_base.update(conf)
                # avoid including Output Condition in Parameter
                parameter_base.pop("Condition", "")
                pco_conf = {"IBOX_PARAMETER": {f"{mapname}{name}": parameter_base}}
                # look for CONDITION key and if found update pco_conf
                condition = conf.get("CONDITION")
                if condition:
                    pco_conf.update({"IBOX_CONDITION": {f"{mapname}{name}": condition}})
                _try_PCO_in_obj(pco_conf)
            if "o" in mode:
                # avoid parsing Parameter Descrption as output one
                conf.pop("Description", "")
                if isinstance(value, int):
                    # Output value must be a string
                    value = str(value)
                elif isinstance(value, str) and value.startswith("get_endvalue"):
                    value = ibox_eval(value)
                output_base = {"Value": value}
                output_base.update(conf)
                if output_base["Value"] != "IBOX_SKIP":
                    output = {"IBOX_OUTPUT": {f"{mapname}{name}": output_base}}
                    _try_PCO_in_obj(output)

        def _process_ibox_auto_pco_key(propname):
            ibox_auto_p = f"{propname}.IBOX_AUTO_P"
            ibox_auto_po = f"{propname}.IBOX_AUTO_PO"
            ibox_pco = f"{propname}.IBOX_PCO"

            # IBOX_AUTO_PO
            for n in [ibox_auto_po, ibox_auto_p]:
                if n in key:
                    # Automatically create parameter
                    _auto_PO(propname, key[n], "p")

            # IBOX_PCO
            if ibox_pco in key:
                # If there is a key ending with {propname}.IBOX_PCO process it
                _try_PCO_in_obj(key[ibox_pco])

        def _proc_custom_obj(base_rootdict, key_value, mapname, propname, prop_is_dict):
            values = {} if prop_is_dict else []

            if not base_rootdict:
                base_rootdict = getattr(cfg, f"{mapname}IBOX_CUSTOM_OBJ{propname}")

            if isinstance(key_value, dict):
                my_iter = iter(key_value.items())
                is_dict = True
            else:
                my_iter = enumerate(key_value)
                is_dict = False

            for n, v in my_iter:
                n_original = n
                rootdict = {"Value": v}
                if isinstance(n, str):
                    # snake_case to Pascal
                    n = n.replace("_", " ").title().replace(" ", "")
                obj_title = n if is_dict else v

                if isinstance(v, dict):
                    # Conf property can be used to process every keys in a different way,
                    # Ex overriding Value key or adding IBOX_PARAMETER and so on...
                    rootdict.update(v.get("Conf", {}))
                    v = v.get("Value", v)
                    obj_title = f"{n}Value"

                rootdict.update(base_rootdict)
                obj = IBOX_Custom_Obj(
                    obj_title.translate(
                        "".maketrans(
                            {":": None, "/": None, "(": None, ")": None, '"': None}
                        )
                    )
                )

                # save IBOX_RESNAME and IBOX_MAPNAME
                IBOX_RESNAME_SAVE = cfg.BUILD_ENVS.IBOX_RESNAME
                IBOX_MAPNAME_SAVE = cfg.BUILD_ENVS.IBOX_MAPNAME
                # set IBOX_RESNAME and IBOX_MAPNAME to call _populate like auto_get_props
                cfg.BUILD_ENVS.IBOX_RESNAME = obj_title
                cfg.BUILD_ENVS.IBOX_MAPNAME = f"{mapname}{propname}"
                cfg.BUILD_ENVS.IBOX_CUSTOM_OBJ_INDEX = n_original
                # populate OBJ
                _populate(obj, rootdict=rootdict, mapname=cfg.BUILD_ENVS.IBOX_MAPNAME)
                # restore IBOX_RESNAME and IBOX_MAPNAME
                cfg.BUILD_ENVS.IBOX_RESNAME = IBOX_RESNAME_SAVE
                cfg.BUILD_ENVS.IBOX_MAPNAME = IBOX_MAPNAME_SAVE

                if prop_is_dict:
                    value = getattr(obj, "Value")
                    values[n_original] = value
                else:
                    value = getattr(obj, "Value")

                    # trick to prepend a value
                    value_ex = getattr(obj, "ValuePrepend", None)
                    if value_ex:
                        values.append(value_ex)

                    if v == "IBOX_IFCONDVALUE":
                        condname = f"{mapname}{propname}{n}"
                        add_obj(
                            get_condition(condname, "not_equals", "IBOX_IFCONDVALUE")
                        )
                        values.append(If(condname, value, Ref("AWS::NoValue")))
                    else:
                        values.append(value)

            # save result in env variable for later use
            cfg.BUILD_ENVS.IBOX_CUSTOM_OBJ_RESULT = values

            return values

        def _linked_obj(linked_obj_data):
            # need to parse them here to have the right values
            lo_name = parse_ibox_key(
                linked_obj_data.get("Name", cfg.BUILD_ENVS.IBOX_RESNAME)
            )
            lo_key = parse_ibox_key(linked_obj_data["Key"])
            lo_type = parse_ibox_key(linked_obj_data["Type"])
            if not lo_type:
                return
            # this way even if without key "For", for cycle will run at least one time
            lo_for_cycle = parse_ibox_key(linked_obj_data.get("For", [""]))

            louc_cfg = {}
            for lo_for_index in lo_for_cycle:
                # need to copy it because it's updated
                lo_conf = deepcopy(
                    linked_obj_data.get(
                        "Conf", {"IBOX_LINKED_OBJ_NAME": cfg.BUILD_ENVS.IBOX_RESNAME}
                    )
                )
                lo_conf["IBOX_ENABLED"] = True
                # for all lo_conf entries, if their value is a string parse it using parse_ibox_key
                for loc_entry_key, loc_entry_value in lo_conf.items():
                    lo_conf[loc_entry_key] = parse_ibox_key(
                        loc_entry_value, conf={"IBOX_LINKED_OBJ_FOR": lo_for_index}
                    )

                linked_obj_key_name = f"{lo_key}{lo_type}{lo_for_index}"
                if not hasattr(cfg, linked_obj_key_name):
                    # usefull when using for-cycle to have multiple targets all using the same source obj
                    linked_obj_key_name = f"{lo_key}{lo_type}"

                target_name = f"{lo_name}{lo_for_index}"

                # get existing object
                if f"{lo_key}{target_name}" == linked_obj_key_name:
                    # source and target are the same, so update the object in place
                    linked_obj = getattr(cfg, linked_obj_key_name)
                else:
                    # copy it, first search for the full name including for index
                    linked_obj = deepcopy(getattr(cfg, linked_obj_key_name))

                # update it with config from IBOX_LINKED_OBJ Conf
                linked_obj.update(lo_conf)

                lo_resname = lo_conf.get("IBOX_RESNAME", f"{lo_key}{lo_name}")
                linked_obj["IBOX_RESNAME"] = f"{lo_resname}{lo_for_index}"

                # automatically add Meta Properties like Condition and UpdateReplacePolicy..
                for meta_prop in ["Condition", "UpdateReplacePolicy"]:
                    source_meta_prop = key.get(meta_prop, getattr(obj, meta_prop, None))
                    source_meta_prop_name = parse_ibox_key(source_meta_prop)
                    if source_meta_prop and meta_prop not in linked_obj:
                        # ..if source obj have it and target not
                        linked_obj[meta_prop] = source_meta_prop_name
                    elif source_meta_prop and meta_prop == "Condition":
                        # if both have Condition create a new condition that AND source and linked ones
                        condition_name_linked_obj = parse_ibox_key(
                            linked_obj[meta_prop],
                            conf={
                                "IBOX_RESNAME": linked_obj["IBOX_RESNAME"],
                                "IBOX_LINKED_OBJ_NAME": lo_conf.get(
                                    "IBOX_LINKED_OBJ_NAME"
                                ),
                                "IBOX_LINKED_OBJ_INDEX": lo_conf.get(
                                    "IBOX_LINKED_OBJ_INDEX"
                                ),
                            },
                        )
                        condition_and_name = (
                            f"{condition_name_linked_obj}And{source_meta_prop_name}"
                        )
                        cfg.Conditions[condition_and_name] = And(
                            Condition(source_meta_prop_name),
                            Condition(condition_name_linked_obj),
                        )
                        linked_obj[meta_prop] = condition_and_name

                # assign to louc_cfg lo_key
                louc_cfg[target_name] = linked_obj

            if cfg.debug:
                pprint(louc_cfg)
            # update cfg and fixedvalues, need to do it this way to avoid overwriting the lo_key and removing all objects
            RP_to_cfg(
                louc_cfg,
                prefix=lo_key,
                mappedvalues=cfg.mappedvalues,
                check_mapped=True,
            )
            # finally update cfg object base key with configuration including mutiple objects
            getattr(cfg, lo_key).update(louc_cfg)

        # Allowed object properties
        props = list(vars(obj)["propnames"])
        props.extend(vars(obj)["attributes"])

        # map obj propnames to props types
        props_types = {n: obj.props.get(n) for n in props}

        # needed by IBOX_BASE used on Resource Properties
        if key.get("IBOX_BASE_REF"):
            cfg.BUILD_ENVS.IBOX_REFNAME = mapname

        # set mapname before processing Parameters, Conditions, Outputs
        if mapname:
            cfg.BUILD_ENVS.IBOX_CURMAP = mapname

        # Parameters, Conditions, Outputs in yaml cfg
        _try_PCO_in_obj(key)

        # For linked resources as r53recordset, update their keys conf.
        # This way they can be enabled or their name can be changed, or so on...
        ibox_linked_obj = key.get("IBOX_LINKED_OBJ")
        if ibox_linked_obj:
            # bad hack to use a dict for ibox_linked_obj, so that i can modify it if needed using the index name
            # but avoid intercepting the "normal" conf that is a dict too (a key named Type must not exist)
            if isinstance(ibox_linked_obj, dict) and "Type" not in ibox_linked_obj:
                for linked_obj in ibox_linked_obj.values():
                    if linked_obj:
                        _linked_obj(linked_obj)
            else:
                _linked_obj(ibox_linked_obj)

        # iterate over both obj props and key - using key order
        for propname in dict(
            list(key.items()) + list(dict.fromkeys(props, None).items())
        ).keys():
            if key.get(propname) == "IBOX_SKIP":
                # remove existing property if exist
                try:
                    del obj.properties[propname]
                except Exception:
                    pass
                continue

            # IBOX KEY TO LOOK FOR
            ibox_auto_p = f"{propname}.IBOX_AUTO_P"
            ibox_auto_po = f"{propname}.IBOX_AUTO_PO"
            ibox_pco = f"{propname}.IBOX_PCO"
            ibox_code = f"{propname}.IBOX_CODE"
            ibox_code_key = f"{propname}.IBOX_CODE_KEY"
            ibox_custom_obj = f"{propname}.IBOX_CUSTOM_OBJ"
            ibox_propname_fixed = f"{propname}@"

            # need to make work @ override even if propname is not in mapped values
            if ibox_propname_fixed in key and propname not in cfg.mappedvalues:
                key[propname] = key[ibox_propname_fixed]
                cfg.fixedvalues[f"{mapname}{propname}"] = key[propname]

            custom_key_only = propname.replace(".IBOX_AUTO_PO", "")

            if not isinstance(obj, (Output, Parameter, Condition)):
                cfg.BUILD_ENVS.IBOX_CURNAME = f"{mapname}{propname}"

            # IBOX_PCO and IBOX_AUTO_PO for Custom Key ONLY
            if (
                ibox_pco in key
                and propname in key
                and propname not in props
                and all(n not in key for n in [ibox_auto_p, ibox_auto_po, ibox_code])
            ):
                # process ibox_pco for custom key not present in obj props
                # but only if there is not a relative ibox_auto_p/o or ibox_code key
                _try_PCO_in_obj(key[ibox_pco])
            elif propname.endswith("IBOX_AUTO_PO") and custom_key_only not in props:
                # process IBOX_AUTO_PO custom key if the relative propname do not exist in resource props
                _auto_PO(
                    custom_key_only,
                    key[propname],
                    "po",
                    f"get_endvalue('{mapname}{custom_key_only}')",
                )

            # IBOX_CODE
            if ibox_code in key and propname in props:
                # If there is a key ending with {prop}.IBOX_CODE  eval it and use it as prop value.
                # First process IBOX_AUTO_PO and IBOX_PCO keys
                _process_ibox_auto_pco_key(propname)
                value = ibox_eval(key[ibox_code])
            elif propname in key and (
                propname in props
                or ibox_custom_obj in key
                or res_obj_type == "AWS::CloudFormation::CustomResource"
            ):
                # there is match between obj prop and a dict key or there is a custom obj
                key_value = key[propname]

                # Process IBOX_AUTO_PO and IBOX_PCO keys
                _process_ibox_auto_pco_key(propname)

                # Avoid Propagating IBOX_KEY to CloudFormationCustomResource
                if (
                    res_obj_type == "AWS::CloudFormation::CustomResource"
                    and propname.startswith("IBOX_")
                ):
                    continue

                # IBOX_CODE_KEY - like IBOX_CODE but only if propname is in key too
                if ibox_code_key in key:
                    value = ibox_eval(key[ibox_code_key])
                # set value
                elif isinstance(key_value, (list, dict)) and ibox_custom_obj in key:
                    # IBOX_CUSTOM_OBJ: to process a list or a dict like a custom obj
                    prop_type = props_types.get(propname)
                    prop_is_dict = False
                    if (
                        isinstance(prop_type, tuple)
                        and isinstance(prop_type[0], type)
                        and prop_type[0].__name__ == "dict"
                    ):
                        prop_is_dict = True
                    value = _proc_custom_obj(
                        key[ibox_custom_obj], key_value, mapname, propname, prop_is_dict
                    )
                elif isinstance(key_value, dict):
                    if res_obj_type == "AWS::CloudFormation::CustomResource":
                        # for CloudFormationCustomResource parse dict
                        value = get_dictvalue(key_value)
                    else:
                        # key value is a dict, get populated object
                        value = _get_obj(obj, key, propname, mapname)
                    if value is None:
                        if cfg.debug:
                            logger.error(f"Error processing KEY: {mapname}{propname}")
                        continue
                elif isinstance(key_value, str) and key_value.startswith(
                    cfg.IBOX_SPECIAL_KEYS
                ):
                    # parse value for IBOX special keys
                    value = parse_ibox_key(key_value)
                elif rootdict:
                    # rootdict is needed by lib/efs.py EFS_FileStorage SGIExtra
                    # where is passed as a dictionary to parse for parameters
                    value = get_endvalue(f"{mapname}{propname}", fixedvalues=rootdict)
                elif isinstance(key_value, str) and key_value.startswith(
                    "get_endvalue("
                ):
                    # Usefull to migrate code in yaml using auto_get_props
                    # get_endvalue is used only when migrating code
                    value = ibox_eval(key_value)
                else:
                    value = get_endvalue(f"{mapname}{propname}")

                if key_value == "IBOX_IFCONDVALUE":
                    # auto add condition and wrap value in AWS If Condition
                    add_obj(
                        get_condition(
                            f"{mapname}{propname}", "not_equals", "IBOX_IFCONDVALUE"
                        )
                    )
                    value = If(f"{mapname}{propname}", value, Ref("AWS::NoValue"))

                # trick to wrapper recursed returned value in If Condition
                try:
                    if_wrapper = key_value["IBOX_IF"]
                except Exception:
                    pass
                else:
                    value = iboxif(if_wrapper, mapname, value)

                if propname == "Condition" and not isinstance(value, str):
                    # Avoid intercepting a Template Condition
                    # as a Resource Condition
                    continue
            else:
                # NO match between propname and cfg keys
                continue

            # Finally set obj property
            try:
                setattr(obj, propname, value)
            except AttributeError:
                setattr(cfg, f"{mapname}{propname}", value)
                pass
            except TypeError as e:
                if cfg.debug:
                    logger.error(f"Error processing KEY {mapname}{propname}: {e}")
                pass
            else:
                # populate IBOX_PROPS dict
                IBOX_PROPS[f"{mapname}{propname}"] = (obj, propname)

                # Automatically create output
                if ibox_auto_po in key:
                    ibox_auto_po_value = key[ibox_auto_po]
                    _auto_PO(propname, ibox_auto_po_value, "o", value)

        # need to redefine it here because it's has been changed by nested supprop
        if not isinstance(obj, (Output, Parameter, Condition)):
            cfg.BUILD_ENVS.IBOX_CURNAME = mapname
            cfg.BUILD_ENVS.IBOX_CURMAP = mapname

        # title override
        try:
            obj.title = parse_ibox_key(key["IBOX_TITLE"])
        except Exception:
            pass

    # End auto_get_props method
    kwargs = {"key": None, "mapname": mapname, "rootdict": None}

    if isinstance(mapname, dict):
        kwargs["rootdict"] = mapname
        kwargs["mapname"] = ""

    _populate(obj, **kwargs)

    return obj
