### Deploy repo changes

`update-baremetal-port` no longer appends a built-in domain suffix to the switch system name it reads from LLDP before storing it as a port's `local_link_connection` `switch_info`. The suffix is now the `[ironic_understack] switch_name_suffix` option, which defaults to empty, so names are stored as found, lower-cased.

If your ports' `switch_info` values carry a domain suffix today, set it before upgrading, or newly inspected ports will get unsuffixed names:

```yaml title="$CLUSTER_NAME/ironic/values.yaml"
conf:
  ironic:
    ironic_understack:
      switch_name_suffix: .example.net
```

Setting it ahead of the upgrade is safe; earlier releases ignore the option.
