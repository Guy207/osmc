#!/bin/bash

. ../common.sh

echo -e "Building package cync-osmc"
dpkg_build files/ cync-osmc.deb
