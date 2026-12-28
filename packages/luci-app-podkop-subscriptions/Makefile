include $(TOPDIR)/rules.mk

PKG_NAME:=luci-app-podkop-subscriptions
PKG_VERSION:=1.2.0
PKG_RELEASE:=1

include $(INCLUDE_DIR)/package.mk

define Package/$(PKG_NAME)
  SECTION:=luci
  PKGARCH:=all
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=Podkop subscription manager
  URL:=https://github.com/Gizex/podkop-blanc-sync
  DEPENDS:=+python3 +luci-base +rpcd +ca-bundle
endef

define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
endef

define Build/Compile
endef

define Package/$(PKG_NAME)/install
	$(CP) ./files/. $(1)/
endef

define Package/$(PKG_NAME)/postinst
#!/bin/sh
[ -n "$$IPKG_INSTROOT" ] || python3 -B /usr/share/podkop-subscriptions/manage.py postinst
endef

define Package/$(PKG_NAME)/prerm
#!/bin/sh
[ -n "$$IPKG_INSTROOT" ] || python3 -B /usr/share/podkop-subscriptions/manage.py prerm
endef

define Package/$(PKG_NAME)/postrm
#!/bin/sh
if [ -z "$$IPKG_INSTROOT" ]; then
    rm -f /tmp/luci-indexcache*
    /etc/init.d/rpcd reload
fi
endef

$(eval $(call BuildPackage,$(PKG_NAME)))
