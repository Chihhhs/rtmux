#
# The Thread-Metric benchmark on RTMux. The sources and the port are in the
# Thread-Metric tree that TM_ROOT names; without it nothing is built here.
#
#   TM_TEST_DURATION, TM_TEST_CYCLES   seconds per interval, intervals per run
#
# The clean target of tests/userland covers this directory's output too.
#

.DEFAULT_GOAL := all

include ../../../mk/def.mk
include ../../../userland/lib/common.mk

ifneq ($(TM_ROOT),)
# A relative TM_ROOT counts from the top of this tree, where make was started.
TM_DIR := $(if $(filter /%,$(TM_ROOT)),$(TM_ROOT),$(abspath $(RTMUX_TOPDIR)/$(TM_ROOT)))
ifeq ($(wildcard $(TM_DIR)/ports/rtmux/Makefile.inc),)
$(error TM_ROOT=$(TM_ROOT) has no RTMux port)
endif
include $(TM_DIR)/ports/rtmux/Makefile.inc
endif

TM_TEST_DURATION ?= 30
TM_TEST_CYCLES ?= 10
CPPFLAGS += $(TM_RTMUX_INC) -I$(RTMUX_TOPDIR)/arch/riscv/include \
            -DTM_TEST_DURATION=$(TM_TEST_DURATION) -DTM_TEST_CYCLES=$(TM_TEST_CYCLES)
CFLAGS += -Wno-conversion

prog = $(firstword $(subst :, ,$(1)))
src = $(TM_DIR)/$(lastword $(subst :, ,$(1)))
obj = $(OBJDIR)/$(notdir $(1:.c=.o))
# The port test has its own objects, compiled with TM_PORT_TEST.
test_obj = $(OBJDIR)/port-test/$(notdir $(1:.c=.o))

TEST_SRCS = $(foreach t,$(TM_RTMUX_TESTS),$(call src,$(t)))
PORT_TEST_SRCS = $(TM_RTMUX_PORT) $(foreach t,$(TM_RTMUX_PORT_TEST),$(call src,$(t)))
PORT_OBJS = $(foreach s,$(TM_RTMUX_PORT),$(call obj,$(s)))
PORT_TEST_OBJS = $(foreach s,$(PORT_TEST_SRCS),$(call test_obj,$(s)))
PROGS = $(foreach t,$(TM_RTMUX_TESTS) $(TM_RTMUX_PORT_TEST),$(BUILD_BASE)/$(call prog,$(t)))

all: $(PROGS)

# The intervals are compiled in, so a change of them must rebuild.
PARAMS = $(TM_DIR) $(TM_TEST_DURATION) $(TM_TEST_CYCLES)
STAMP = $(OBJDIR)/params.stamp
$(STAMP): FORCE
	@mkdir -p $(@D)
	$(Q)echo '$(PARAMS)' | cmp -s - $@ || echo '$(PARAMS)' > $@

# compile-rule OBJECT SOURCE FLAGS
define compile-rule
$(1): $(2) $(STAMP)
	@mkdir -p $$(@D)
	$$(msg) CC $$@
	$$(Q)$$(CC) $$(CPPFLAGS) $(3) $$(CFLAGS) $$(DEPFLAGS) -c -o $$@ $$<
endef
$(foreach s,$(TM_RTMUX_PORT) $(TEST_SRCS),\
    $(eval $(call compile-rule,$(call obj,$(s)),$(s),)))
$(foreach s,$(PORT_TEST_SRCS),\
    $(eval $(call compile-rule,$(call test_obj,$(s)),$(s),-DTM_PORT_TEST)))

# link-rule PROGRAM OBJECTS
define link-rule
$(BUILD_BASE)/$(1): $(2) $(CRT0_O) $(LIBC_SO)
	@mkdir -p $$(@D)
	$$(msg) LD $$@
	$$(Q)$$(LD) -nostdlib -o $$@ $(CRT0_O) $(2) $(LIBC_SO)
endef
$(foreach t,$(TM_RTMUX_TESTS),\
    $(eval $(call link-rule,$(call prog,$(t)),$(call obj,$(call src,$(t))) $(PORT_OBJS))))
$(foreach t,$(TM_RTMUX_PORT_TEST),\
    $(eval $(call link-rule,$(call prog,$(t)),$(PORT_TEST_OBJS))))

install: all
	$(Q)mkdir -p $(INITRAMFS_DIR)/bin
	$(Q)for p in $(PROGS); do \
		cp $$p $(INITRAMFS_DIR)/bin/ || exit 1; \
		$(STRIP) --strip-unneeded $(INITRAMFS_DIR)/bin/$${p##*/} || exit 1; \
	done

.PHONY: all install FORCE

$(eval $(call dep-include,$(PORT_OBJS) $(PORT_TEST_OBJS) $(foreach s,$(TEST_SRCS),$(call obj,$(s)))))
