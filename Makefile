# interface - make install: the command interface in BINDIR (symbolic link to this tree)
#             make deb:     the package osmo-banc-interface, into dist/ (Ubuntu 24.04)
BINDIR ?= /usr/local/bin

.PHONY: install uninstall check deb
install:
	install -d $(BINDIR)
	ln -sfn $(CURDIR)/interface $(BINDIR)/interface
	@echo "interface -> $(BINDIR)/interface"

uninstall:
	case "$$(readlink $(BINDIR)/interface)" in $(CURDIR)/*) unlink $(BINDIR)/interface ;; esac

check:
	bash -n interface
	./interface env >/dev/null
	@echo "interface : ok"

deb:
	dpkg-buildpackage -us -uc -b
	mkdir -p dist && mv ../osmo-banc-interface_*.deb dist/
	-unlink ../$$(ls .. | grep -m1 '^osmo-banc-interface_.*\.buildinfo$$') 2>/dev/null; true
	@ls dist/*.deb
