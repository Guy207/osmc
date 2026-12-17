#!/bin/bash

. ../common.sh

echo -e "Building package dex-osmc"
dpkg_build files/ dex-osmc.deb
