# interface - make install: the command interface in BINDIR (symbolic link to this tree)
#             make deb:     the package osmo-banc-interface, into dist/ (Ubuntu 24.04)
BINDIR ?= /usr/local/bin

.PHONY: install uninstall check deb
install:
	install -d $(BINDIR)
	ln -sfn $(CURDIR)/interface $(BINDIR)/interface
	ln -sfn $(CURDIR)/grgsm $(BINDIR)/grgsm
	ln -sfn $(CURDIR)/no_rf $(BINDIR)/no_rf
	ln -sfn $(CURDIR)/pont/norf.py $(BINDIR)/norf
	@echo "interface -> $(BINDIR)/interface"

uninstall:
	case "$$(readlink $(BINDIR)/interface)" in $(CURDIR)/*) unlink $(BINDIR)/interface ;; esac

check:
	bash -n interface
	./interface env >/dev/null
	@echo "interface : ok"

# make deb: the package osmo-banc-interface into dist/ (Ubuntu 24.04; needs dpkg-dev and debhelper).
# Built in a copy: nothing is left beside the repository. -d: nothing is compiled, no build-essential needed.
.PHONY: deb
deb:
	@command -v dpkg-buildpackage >/dev/null || { echo "sudo apt install dpkg-dev debhelper"; exit 1; }
	@D="$$(mktemp -d)" && mkdir "$$D/src" \
	  && tar --exclude=./dist --exclude=./.git -cf - . | tar -C "$$D/src" -xf - \
	  && (cd "$$D/src" && dpkg-buildpackage -us -uc -b -d >"$$D/build.log" 2>&1 || { tail -20 "$$D/build.log"; exit 1; }) \
	  && mkdir -p dist && cp "$$D"/osmo-banc-interface_*.deb dist/ && rm -r "$$D"
	@ls -1 dist/osmo-banc-interface_*.deb
